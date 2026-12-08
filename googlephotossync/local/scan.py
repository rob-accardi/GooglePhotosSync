"""Scanning the folders on this computer (see folders.py) into the local_files table.

Every photo and video in the folders and their subfolders is listed. Its details are read
through Windows (details.py) only if the file is new or its size or date modified changed,
so later scans are much faster than the first. The same goes for each file's fingerprint
(SHA-1 of the whole file), used to match it to Google items. Files that are gone are removed from the
table, except in folders that can't be found right now (e.g. an unplugged drive).
"""

import getpass
import hashlib
import os
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pythoncom

from .. import db, matching
from . import folders
from .computer import computer_id, computer_name
from .details import kind_of, read_details

SAVE_EVERY = 200  # files per database write; also how often progress is saved

_lock = threading.Lock()
_running = False
_stop_requested = threading.Event()
_progress: dict = {}  # how far the current scan has got, for the web page


def start() -> None:
    global _running
    if not folders.list_folders():
        raise ValueError("Add a folder first.")
    from .. import copy_details  # here, since copy_details uses this module
    if copy_details.is_running():
        raise RuntimeError("Wait for the details to finish copying to files first.")
    with _lock:
        if _running:
            raise RuntimeError("A scan is already running.")
        _running = True
    _stop_requested.clear()
    _progress.clear()
    _progress.update(files=0, total=None, details_read=0, folder=None, started=_now())
    threading.Thread(target=_worker, daemon=True).start()


def stop() -> None:
    """Ask a running scan to stop. What it read so far is kept; nothing is removed."""
    _stop_requested.set()


def status() -> dict:
    computer = computer_id()
    return {
        "computer_name": computer_name(),
        "running": _running,
        "stopping": _running and _stop_requested.is_set(),
        "progress": _progress if _running else None,
        "last_scan": db.last_local_scan(computer),
        "totals": db.local_totals(computer),
        "unreadable": db.unreadable_local_files(computer),
    }


def _worker() -> None:
    global _running
    computer, user = computer_id(), getpass.getuser()
    pythoncom.CoInitialize()  # Windows' file properties need this on every thread that uses them
    try:
        with closing(db.connect()) as conn:
            scan_id = db.start_local_scan(conn, computer)
            status, error = "failed", None
            try:
                status = _scan(conn, scan_id, computer, user)
                if status == "done":
                    matching.run(conn, computer)
            except Exception as e:  # anything unexpected; shown on the page
                error = str(e).splitlines()[0] if str(e) else type(e).__name__
                raise
            finally:
                db.update_local_scan(conn, scan_id, status=status, error=error,
                                     files_seen=_progress["files"], details_read=_progress["details_read"])
    finally:
        pythoncom.CoUninitialize()
        with _lock:
            _running = False


def _scan(conn, scan_id: int, computer: str, user: str) -> str:
    saved = db.local_file_states(conn, computer)
    listed = folders.list_folders()
    # list the files first (quick), so the page can show how far the scan has got
    found: list[tuple[str, str, str, str]] = []  # (path, folder, name, kind)
    for folder in (f["path"] for f in listed if f["found"]):
        for dirpath, dirs, files in os.walk(folder):
            if _stop_requested.is_set():
                return "stopped"
            # FreeFileSync's temporary folders hold files it's about to send to the Recycle Bin
            dirs[:] = [d for d in dirs if not d.lower().endswith(".ffs_tmp")]
            _progress["folder"] = dirpath
            for name in files:
                if kind := kind_of(Path(name).suffix):
                    found.append((os.path.join(dirpath, name), dirpath, name, kind))
    _progress["total"] = len(found)

    seen: set[str] = set()
    batch: list[dict] = []
    for path, dirpath, name, kind in found:
        if _stop_requested.is_set():
            db.save_local_files(conn, batch)
            return "stopped"
        _progress["folder"] = dirpath
        try:
            info = os.stat(path)
        except OSError:
            continue  # deleted or locked since the folder was listed
        modified = datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds")
        row = {"computer": computer, "path": path, "folder": dirpath, "name": name, "kind": kind,
               "size": info.st_size, "modified": modified, "windows_user": user}
        old = saved.get(path)
        unchanged = old and old[0] == info.st_size and old[1] == modified
        if not (unchanged and old[2]):
            row.update(read_file_details(path, kind))
        if not (unchanged and old[3]):
            row["sha1"] = fingerprint(path)
        if not (unchanged and old[2] and old[3]):
            _progress["details_read"] += 1
        batch.append(row)
        seen.add(path)
        _progress["files"] += 1
        if len(batch) >= SAVE_EVERY:
            db.save_local_files(conn, batch)
            batch = []
            db.update_local_scan(conn, scan_id, files_seen=_progress["files"],
                                 details_read=_progress["details_read"])
    db.save_local_files(conn, batch)

    # Remove files that are gone: ones not seen in a folder that was scanned, and ones in
    # folders no longer in the list. Keep ones in listed folders that can't be found right now.
    missing = [Path(f["path"]) for f in listed if not f["found"]]
    gone = [p for p in saved if p not in seen and not any(Path(p).is_relative_to(m) for m in missing)]
    db.remove_local_files(conn, computer, gone)
    db.update_local_scan(conn, scan_id, removed=len(gone))
    return "done"


def read_file_details(path: str, kind: str) -> dict:
    try:
        details = read_details(path, kind)
    except Exception as e:
        return {"details_read": _now(), "details_error": str(e).splitlines()[0] or type(e).__name__}
    return {**vars(details), "details_read": _now(), "details_error": None}


def fingerprint(path: str) -> str | None:
    """SHA-1 of the whole file, as hex; None if it can't be read."""
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
