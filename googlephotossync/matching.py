"""Pairing Google items with local files (requirement 3), saved in the matches table.

A Google item's dedup key is the SHA-1 fingerprint of the file as it was uploaded (base64,
URL-safe), even if Google re-compressed its copy. So a local file whose fingerprint equals
it is the same file: a "fingerprint" pair. A local file changed since upload (e.g. details
written into it) has a new fingerprint, so items left unpaired are matched by name:

- same file name (ignoring upper/lower case, and a "(1)" added by Google's zip) and the same kind (photo or video), and
- videos: lengths within NAME_MATCH_LENGTH_MS of each other;
  photos: the same date taken (within NAME_MATCH_DATE_SECONDS), or the same width and height.

Pairs made by file contents, or approved or made by the user, are kept once found, even if a file changes
later, until one side is deleted. Pairs made by name are worked out again each run, closest first.
Pairs the user unpaired (rejected_pairs) are never made again. Pairs the user made by hand
(method "manual") are added by db.pair_by_hand, not here.
Runs after each folder scan and each Google run, for every account on this computer.
"""

import base64
import binascii
import re
import sqlite3
from datetime import datetime

NAME_MATCH_LENGTH_MS = 2000
NAME_MATCH_DATE_SECONDS = 2


def run(conn: sqlite3.Connection, computer: str) -> int:
    """Find new pairs on this computer; returns how many were added. Pairs made by name that the user
    hasn't approved are worked out again each time, so a better match found later replaces them."""
    now = datetime.now().isoformat(timespec="seconds")
    with conn:
        # one side is gone: the Google item was deleted, or the file is no longer on this computer
        conn.execute("""DELETE FROM matches WHERE computer = ? AND NOT EXISTS (
            SELECT 1 FROM google_items g WHERE g.account = matches.account AND g.media_key = matches.media_key
            AND g.removed IS NULL)""", (computer,))
        conn.execute("""DELETE FROM matches WHERE computer = ? AND NOT EXISTS (
            SELECT 1 FROM local_files l WHERE l.computer = matches.computer AND l.path = matches.path)""", (computer,))
        conn.execute("DELETE FROM matches WHERE computer = ? AND method = 'name' AND checked IS NULL", (computer,))

    paired = {(r["account"], r["media_key"]) for r in conn.execute(
        "SELECT DISTINCT account, media_key FROM matches WHERE computer = ?", (computer,))}
    files_paired = {(r["account"], r["path"]) for r in conn.execute(
        "SELECT DISTINCT account, path FROM matches WHERE computer = ?", (computer,))}
    rejected = {(r["account"], r["media_key"], r["path"]) for r in conn.execute(
        "SELECT account, media_key, path FROM rejected_pairs WHERE computer = ?", (computer,))}
    by_fingerprint: dict[str, list[sqlite3.Row]] = {}
    by_name: dict[str, list[sqlite3.Row]] = {}
    for f in conn.execute("SELECT path, name, kind, sha1, duration_ms, media_created, width, height "
                          "FROM local_files WHERE computer = ?", (computer,)):
        if f["sha1"]:
            by_fingerprint.setdefault(f["sha1"], []).append(f)
        by_name.setdefault(_plain_name(f["name"]), []).append(f)

    new = []
    by_name_candidates = []  # (how far apart, account, media_key, path)
    for g in conn.execute("SELECT account, media_key, kind, file_name, dedup_key, duration_ms, taken_utc, "
                          "width, height FROM google_items WHERE removed IS NULL"):
        if (g["account"], g["media_key"]) in paired:
            continue
        allowed = lambda f: (g["account"], g["media_key"], f["path"]) not in rejected
        files = [f for f in by_fingerprint.get(_dedup_key_to_sha1(g["dedup_key"]), []) if allowed(f)]
        if files:
            new += [(g["account"], g["media_key"], computer, f["path"], "fingerprint", now) for f in files]
            files_paired.update((g["account"], f["path"]) for f in files)
        elif g["file_name"]:
            by_name_candidates += [(_how_far_apart(g, f), g["account"], g["media_key"], f["path"])
                                   for f in by_name.get(_plain_name(g["file_name"]), []) if allowed(f) and _same_by_name(g, f)]

    # By name, each item and each file is paired at most once, closest first: names repeat
    # (e.g. VIDEO0050.mp4 from two different years), and the lengths or dates can be close.
    items_paired = set()
    for _, account, media_key, path in sorted(by_name_candidates):
        if (account, media_key) in items_paired or (account, path) in files_paired:
            continue
        items_paired.add((account, media_key))
        files_paired.add((account, path))
        new.append((account, media_key, computer, path, "name", now))

    with conn:
        conn.executemany("INSERT OR IGNORE INTO matches (account, media_key, computer, path, method, matched) "
                         "VALUES (?, ?, ?, ?, ?, ?)", new)
    return len(new)


def _how_far_apart(g: sqlite3.Row, f: sqlite3.Row) -> float:
    """For choosing the closest of several same-name matches: the difference in length (videos)
    or date (photos; a photo matched by resolution alone comes after those matched by date)."""
    if g["kind"] == "video":
        return abs(g["duration_ms"] - f["duration_ms"]) / 1000
    seconds = _seconds_apart(g["taken_utc"], f["media_created"])
    return seconds if seconds <= NAME_MATCH_DATE_SECONDS else 1e12


def _plain_name(name: str) -> str:
    """The name in lower case without a "(1)", "(2)"... before the extension. Google's album zip
    adds one when two items share a name, e.g. IMAG0078.jpg and IMAG0078(1).jpg."""
    return re.sub(r"\s*\(\d+\)(?=\.[^.]*$)", "", name).lower()


def _dedup_key_to_sha1(key: str | None) -> str | None:
    if not key:
        return None
    try:
        return base64.urlsafe_b64decode(key + "=" * (-len(key) % 4)).hex()
    except (binascii.Error, ValueError):
        return None


def _same_by_name(g: sqlite3.Row, f: sqlite3.Row) -> bool:
    """Same name already checked: is it also the same kind, with a matching length or date/size?"""
    if g["kind"] != f["kind"]:
        return False
    if g["kind"] == "video":
        return (g["duration_ms"] is not None and f["duration_ms"] is not None
                and abs(g["duration_ms"] - f["duration_ms"]) <= NAME_MATCH_LENGTH_MS)
    same_size = g["width"] and g["width"] == f["width"] and g["height"] == f["height"]
    return bool(same_size or _seconds_apart(g["taken_utc"], f["media_created"]) <= NAME_MATCH_DATE_SECONDS)


def _seconds_apart(a: str | None, b: str | None) -> float:
    if not a or not b:
        return float("inf")
    return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds())
