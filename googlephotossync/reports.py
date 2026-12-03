"""Reports comparing Google items with local files (requirements section 4).

google_only (4.1): Google items not paired with any file on this computer (see matching.py),
each with unpaired local files that might still be the same photo or video (except files the
user said aren't, in rejected_pairs):

- same name: the name matches but the length, date or resolution didn't, so matching.py didn't pair them;
- different extension: same name before the extension (e.g. IMG_1234.HEIC and IMG_1234.jpg);
- similar name: the same name once copy and edit endings are removed (e.g. "IMG_1234 (1).jpg",
  "IMG_1234-edited.jpg", "IMG_1234 - Copy.jpg").

pairs_to_check: pairs not proven by file contents (made by name, length, date or resolution, or by the
user), for the user to look over and unpair if wrong.
"""

import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import PurePath

from . import db
from .matching import NAME_MATCH_DATE_SECONDS, _seconds_apart

MAX_SUGGESTIONS = 5

# endings that copies and edited versions get added to the name, removed one at a time from the end
_NAME_ENDINGS = re.compile(r"(\s*\(\d+\)|\s*-\s*copy|[ _-]copy|[ _-]edited|~\d+)$", re.IGNORECASE)


def google_only(account: str, computer: str) -> dict:
    with closing(db.connect()) as conn:
        items = conn.execute("""
            SELECT media_key, kind, file_name, description, taken_utc, duration_ms, width, height, size,
                   thumbnail_url
            FROM google_items g WHERE account = ? AND removed IS NULL AND NOT EXISTS (
                SELECT 1 FROM matches m WHERE m.account = g.account AND m.media_key = g.media_key
                AND m.computer = ?)
            ORDER BY taken_utc DESC""", (account, computer)).fetchall()
        files = conn.execute("""
            SELECT path, name, kind, media_created, duration_ms, width, height, size, title
            FROM local_files l WHERE computer = ? AND NOT EXISTS (
                SELECT 1 FROM matches m WHERE m.computer = l.computer AND m.path = l.path)""",
            (computer,)).fetchall()
        rejected = {(r["media_key"], r["path"]) for r in conn.execute(
            "SELECT media_key, path FROM rejected_pairs WHERE account = ? AND computer = ?", (account, computer))}

    by_name: dict[str, list[sqlite3.Row]] = {}
    by_stem: dict[str, list[sqlite3.Row]] = {}
    by_base: dict[str, list[sqlite3.Row]] = {}
    for f in files:
        by_name.setdefault(f["name"].lower(), []).append(f)
        by_stem.setdefault(_stem(f["name"]), []).append(f)
        by_base.setdefault(_base_name(f["name"]), []).append(f)

    rows = []
    for g in items:
        suggestions = _suggestions(g, by_name, by_stem, by_base, rejected) if g["file_name"] else []
        rows.append({**dict(g), "suggestions": suggestions})
    return {
        "account": account,
        "computer": computer,
        "local_files": len(files),
        "items": rows,
    }


def missing_items(account: str, computer: str) -> tuple[list[dict], int]:
    """For the download albums (4.1.1): items missing from this computer with no match suggestion left,
    as {media_key, size}, oldest first; and how many items were left out because they still have one."""
    items = google_only(account, computer)["items"]
    missing = sorted((i for i in items if not i["suggestions"]), key=lambda i: i["taken_utc"] or "")
    return ([{"media_key": i["media_key"], "size": i["size"] or 0} for i in missing],
            sum(1 for i in items if i["suggestions"]))


def pairs_to_check(account: str, computer: str) -> dict:
    with closing(db.connect()) as conn:
        rows = conn.execute("""
            SELECT m.method, m.matched, m.checked,
                   g.media_key, g.kind, g.file_name, g.description, g.taken_utc, g.duration_ms, g.width,
                   g.height, g.size,
                   l.path, l.name AS l_name, l.kind AS l_kind, l.media_created AS l_media_created,
                   l.duration_ms AS l_duration_ms, l.width AS l_width, l.height AS l_height,
                   l.size AS l_size, l.title AS l_title
            FROM matches m
            JOIN google_items g ON g.account = m.account AND g.media_key = m.media_key
            JOIN local_files l ON l.computer = m.computer AND l.path = m.path
            WHERE m.account = ? AND m.computer = ? AND m.method != 'fingerprint'""", (account, computer)).fetchall()
    pairs = []
    for r in rows:
        r = dict(r)
        local = {k[2:]: r.pop(k) for k in list(r) if k.startswith("l_")}
        local["path"] = r.pop("path")
        pairs.append({**r, "how": _how_paired(r, local), "local": local})
    return {"account": account, "computer": computer, "pairs": pairs}


def _how_paired(g: dict, f: dict) -> str:
    if g["method"] == "manual":
        return "Paired by you"
    if g["kind"] == "video":
        return "Same name and length"
    if _seconds_apart(g["taken_utc"], f["media_created"]) <= NAME_MATCH_DATE_SECONDS:
        return "Same name and date"
    return "Same name and resolution"


def _suggestions(g: sqlite3.Row, by_name: dict, by_stem: dict, by_base: dict,
                 rejected: set[tuple[str, str]]) -> list[dict]:
    """Up to MAX_SUGGESTIONS files, skipping ones the user said aren't this item."""
    name = g["file_name"]
    found: dict[str, dict] = {}  # path -> suggestion; the first (strongest) reason for a file wins
    candidates = [(f, lambda f: "Same name, " + _how_different(g, f)) for f in by_name.get(name.lower(), [])]
    candidates += [(f, lambda f: f"Different extension ({PurePath(f['name']).suffix})")
                   for f in by_stem.get(_stem(name), [])]
    candidates += [(f, lambda f: "Similar name") for f in by_base.get(_base_name(name), [])]
    for f, reason in candidates:
        if f["path"] not in found and (g["media_key"], f["path"]) not in rejected:
            found[f["path"]] = _suggestion(f, reason(f))
    return list(found.values())[:MAX_SUGGESTIONS]


def _suggestion(f: sqlite3.Row, reason: str) -> dict:
    return {**dict(f), "reason": reason}


def _how_different(g: sqlite3.Row, f: sqlite3.Row) -> str:
    """Why a same-name file wasn't paired, e.g. "length differs by 4 s"."""
    if g["kind"] != f["kind"]:
        return f"but this one is a {f['kind']}"
    if g["kind"] == "video":
        if g["duration_ms"] is None or f["duration_ms"] is None:
            return "length unknown"
        return f"length differs by {_span(abs(g['duration_ms'] - f['duration_ms']) / 1000)}"
    parts = []
    if g["taken_utc"] and f["media_created"]:
        seconds = abs((datetime.fromisoformat(g["taken_utc"]) - datetime.fromisoformat(f["media_created"]))
                      .total_seconds())
        parts.append(f"date differs by {_span(seconds)}")
    else:
        parts.append("date unknown")
    if g["width"] and f["width"] and (g["width"], g["height"]) != (f["width"], f["height"]):
        parts.append("different resolution")
    return ", ".join(parts)


def _span(seconds: float) -> str:
    """e.g. "4 s", "12 min", "5 h", "3 days"."""
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.0f} h"
    return f"{seconds / 86400:.0f} days"


def _stem(name: str) -> str:
    return PurePath(name).stem.lower()


def _base_name(name: str) -> str:
    stem = _stem(name)
    while (shorter := _NAME_ENDINGS.sub("", stem)) != stem:
        stem = shorter
    return stem.strip()
