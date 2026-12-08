"""Copying details from Google items to their paired local files (requirements section 5).

Three details can be copied, each chosen by the user:

- date: Google's date taken, written as the file's "Date taken" (photos) or "Media created" (videos);
- description: Google's description, written as the file's Title (where the old app put it too);
- modified: the file's date modified, set to the same date.

Dates and titles are written through Windows' file properties, the same ones details.py reads.
Windows saves a photo's date taken as a clock time with no time zone, in this computer's time zone.
So a photo gets the clock time where it was taken (Google's date plus its time zone), and is compared
by clock time too. A video's "Media created" is saved as a moment in time, so it's compared as one.

Only pairs made from identical files or approved by the user are offered, unless the user also asks
for pairs they haven't reviewed. A file paired with more than one Google item is left out, since it
can't be told which item's details are right. A detail is left out if Google has none or the file
already has the same value (5.2). After writing, each file's details are read again and saved (5.3).
"""

import gc
import os
import subprocess
import threading
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pythoncom
import pywintypes
from win32com.propsys import propsys, pscon

from . import db
from .local import other_tools, scan
from .local.clock import local_to_utc, utc_to_local
from .local.computer import computer_id

FIELDS = ("date", "description", "modified")
NO_DETAILS_TYPES = {".bmp"}  # no place for a date taken or title; only the date modified can be set
SAME_WITHIN_SECONDS = 1  # files keep whole seconds only

_GPS_READWRITE = 2

_lock = threading.Lock()
_running = False
_stop_requested = threading.Event()
_progress: dict = {}
_last: dict | None = None  # how the last run went, for the page


def plan(account: str, computer: str) -> dict:
    """Every file that would change, with the changes for each detail (all three, whatever the
    user picks), and counts of pairs left out."""
    with closing(db.connect()) as conn:
        rows = conn.execute("""
            SELECT m.method, m.checked, g.media_key, g.kind, g.file_name, g.description, g.taken_utc,
                   g.taken_utc_offset_ms, l.path, l.kind AS l_kind, l.media_created, l.title, l.modified
            FROM matches m
            JOIN google_items g ON g.account = m.account AND g.media_key = m.media_key AND g.removed IS NULL
            JOIN local_files l ON l.computer = m.computer AND l.path = m.path
            WHERE m.account = ? AND m.computer = ?""", (account, computer)).fetchall()
    pair_counts = Counter(r["path"] for r in rows)
    files, more_than_one = [], 0
    for r in rows:
        if pair_counts[r["path"]] > 1:
            more_than_one += 1
            continue
        changes = _changes(r)
        if changes:
            files.append({
                "media_key": r["media_key"], "file_name": r["file_name"], "kind": r["l_kind"],
                "path": r["path"], "reviewed": r["method"] == "fingerprint" or r["checked"] is not None,
                "changes": changes,
                # Google's date taken, for setting the date modified last even if it already matched
                # (saving the other details changes it)
                "taken": _clock(_moment_to_write(r["taken_utc"], r["taken_utc_offset_ms"], r["l_kind"]).isoformat())
                         if r["taken_utc"] else None,
            })
    files.sort(key=lambda f: f["path"].lower())
    return {"account": account, "files": files, "more_than_one": more_than_one}


def _changes(r) -> dict:
    """{field: {"now": ..., "google": ...}} for each detail that differs; dates as clock times on
    this computer (or where a photo was taken), ISO without a time zone."""
    changes = {}
    holds_details = Path(r["path"]).suffix.lower() not in NO_DETAILS_TYPES
    if r["taken_utc"]:
        moment = _moment_to_write(r["taken_utc"], r["taken_utc_offset_ms"], r["l_kind"])
        day_only = Path(r["path"]).suffix.lower() in other_tools.DAY_ONLY_TYPES
        if holds_details and not (_same_day(moment, r["media_created"]) if day_only
                                  else _same_moment(moment, r["media_created"])):
            changes["date"] = {"now": _clock(r["media_created"]), "google": _clock(moment.isoformat())}
        if not _same_moment(moment, r["modified"]):
            changes["modified"] = {"now": _clock(r["modified"]), "google": _clock(moment.isoformat())}
    description = (r["description"] or "").strip()
    if holds_details and description and description != (r["title"] or "").strip():
        changes["description"] = {"now": r["title"], "google": description}
    return changes


def _moment_to_write(taken_utc: str, offset_ms: int | None, kind: str) -> datetime:
    """The moment to give Windows. For a photo, the one whose clock time on this computer is the
    clock time where it was taken, since Windows saves the photo's date as this computer's clock time."""
    taken = datetime.fromisoformat(taken_utc)
    if taken.tzinfo is None:
        taken = taken.replace(tzinfo=timezone.utc)
    if kind == "photo" and offset_ms is not None:
        clock_where_taken = (taken + timedelta(milliseconds=offset_ms)).replace(tzinfo=None)
        return local_to_utc(clock_where_taken)  # that clock time, on this computer
    return taken.astimezone(timezone.utc)


def _same_moment(moment: datetime, saved: str | None) -> bool:
    return bool(saved) and abs((datetime.fromisoformat(saved) - moment).total_seconds()) <= SAME_WITHIN_SECONDS


def _same_day(moment: datetime, saved: str | None) -> bool:
    """For files that hold a date with no time: the same day on this computer."""
    return bool(saved) and utc_to_local(datetime.fromisoformat(saved)).date() == utc_to_local(moment).date()


def _clock(iso: str | None) -> str | None:
    """A saved UTC time as this computer's clock time, ISO without a time zone."""
    return utc_to_local(datetime.fromisoformat(iso)).isoformat() if iso else None


def start(account: str, fields: list[str], paths: list[str]) -> None:
    """Write the chosen details to the chosen files, in the background."""
    global _running
    fields = [f for f in fields if f in FIELDS]
    if not fields:
        raise ValueError("Choose at least one detail to copy.")
    if not paths:
        raise ValueError("There are no files to change.")
    if scan.status()["running"]:
        raise RuntimeError("Wait for the folder scan to finish first.")
    with _lock:
        if _running:
            raise RuntimeError("Details are already being copied.")
        _running = True
    _stop_requested.clear()
    _progress.clear()
    _progress.update(done=0, total=len(paths), started=_now())
    threading.Thread(target=_worker, args=(account, computer_id(), fields, set(paths)), daemon=True).start()


def stop() -> None:
    _stop_requested.set()


def is_running() -> bool:
    return _running


def status() -> dict:
    return {"running": _running, "stopping": _running and _stop_requested.is_set(),
            "progress": _progress if _running else None, "last": _last}


def _worker(account: str, computer: str, fields: list[str], paths: set[str]) -> None:
    global _running, _last
    changed, failed, outcome = 0, [], "done"
    pythoncom.CoInitialize()
    try:
        # work from the plan as it is now, in case anything changed since the page loaded it
        files = [f for f in plan(account, computer)["files"] if f["path"] in paths]
        _progress["total"] = len(files)
        with closing(db.connect()) as conn:
            for f in files:
                if _stop_requested.is_set():
                    outcome = "stopped"
                    break
                errors = _write(f, fields)
                if len(errors) < len([x for x in fields if x in f["changes"]]):
                    changed += 1
                failed += [{"path": f["path"], "error": e} for e in errors]
                _rescan(conn, computer, f["path"], f["kind"])
                _progress["done"] += 1
    except Exception as e:
        outcome = "failed"
        failed.append({"path": "", "error": str(e).splitlines()[0] if str(e) else type(e).__name__})
    finally:
        pythoncom.CoUninitialize()
        _last = {"status": outcome, "finished": _now(), "changed": changed, "failed": failed[:500],
                 "failed_count": len(failed)}
        with _lock:
            _running = False


def _write(f: dict, fields: list[str]) -> list[str]:
    """Write the file's chosen changes; returns what went wrong, if anything."""
    changes, path, errors = f["changes"], f["path"], []
    if not os.path.exists(path):
        return ["The file isn't there any more."]
    if other_tools.handles(path):
        moment = _to_moment(changes["date"]["google"]) if "date" in fields and "date" in changes else None
        title = changes["description"]["google"] if "description" in fields and "description" in changes else None
        if moment or title:
            try:
                other_tools.write(path, f["kind"], moment, title)
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                errors.append(f"Details couldn't be saved: {_reason(e)}")
        return errors + _set_modified(f, fields)
    properties = []
    if "date" in fields and "date" in changes:
        key = pscon.PKEY_Photo_DateTaken if f["kind"] == "photo" else pscon.PKEY_Media_DateEncoded
        value = propsys.PROPVARIANTType(pywintypes.Time(_to_moment(changes["date"]["google"])), pythoncom.VT_FILETIME)
        properties.append(("Date taken" if f["kind"] == "photo" else "Media created", key, value))
    if "description" in fields and "description" in changes:
        properties.append(("Title", pscon.PKEY_Title, propsys.PROPVARIANTType(changes["description"]["google"])))
    for label, key, value in properties:
        try:
            _set_property(path, key, value)
        except Exception as e:
            errors.append(f"{label} couldn't be saved: {_reason(e)}")
    return errors + _set_modified(f, fields)


def _set_modified(f: dict, fields: list[str]) -> list[str]:
    """Done last, and whenever the option is chosen, since saving a date or title changes the date modified."""
    if "modified" not in fields or not f.get("taken"):
        return []
    try:
        moment = _to_moment(f["taken"]).timestamp()
        os.utime(f["path"], (moment, moment))
    except (OSError, ValueError, OverflowError) as e:
        return [f"Date modified couldn't be changed: {_reason(e)}"]
    return []


def _set_property(path: str, key, value) -> None:
    """Windows keeps the file locked until the property store is released, even after a failed
    write, so it's released right away; otherwise the next write to the file fails as "in use"."""
    store = propsys.SHGetPropertyStoreFromParsingName(path, None, _GPS_READWRITE, propsys.IID_IPropertyStore)
    try:
        store.SetValue(key, value)
        store.Commit()
    finally:
        del store
        gc.collect()


def _to_moment(clock: str) -> datetime:
    """A clock time on this computer (from _changes) as a moment in time."""
    return local_to_utc(datetime.fromisoformat(clock))


def _reason(e: Exception) -> str:
    if isinstance(e, pywintypes.com_error) and len(e.args) > 1 and e.args[1]:
        return str(e.args[1])
    return str(e).splitlines()[0] if str(e) else type(e).__name__


def _rescan(conn, computer: str, path: str, kind: str) -> None:
    """Read the file's size, date modified, details and fingerprint again and save them (5.3)."""
    try:
        info = os.stat(path)
    except OSError:
        return  # gone; the next folder scan removes it
    row = {"computer": computer, "path": path, "folder": os.path.dirname(path), "name": os.path.basename(path),
           "kind": kind, "size": info.st_size,
           "modified": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds"),
           "windows_user": None, **scan.read_file_details(path, kind)}
    row["sha1"] = scan.fingerprint(path)
    old = conn.execute("SELECT windows_user FROM local_files WHERE computer = ? AND path = ?",
                       (computer, path)).fetchone()
    row["windows_user"] = old["windows_user"] if old else None
    db.save_local_files(conn, [row])


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
