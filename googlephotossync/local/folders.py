"""The folders on this computer to scan for photos and videos.

Kept in settings.json in the data folder, which belongs to this computer, so each computer has its own list.
Folders are picked with the Windows folder picker, which the server opens on this computer's screen.
"""

import threading
from pathlib import Path

from ..settings import load_settings, save_settings

_SETTING = "local_folders"
_picker_lock = threading.Lock()  # one folder picker at a time


def list_folders() -> list[dict]:
    """The saved folders, each with whether it can be found right now (a drive may be unplugged)."""
    return [{"path": path, "found": Path(path).is_dir()} for path in _load()]


def pick_folder() -> dict:
    """Open the folder picker and add the chosen folder. Returns {"added": path} or
    {"added": None} if the picker was cancelled. Raises ValueError if the folder is already covered."""
    if not _picker_lock.acquire(blocking=False):
        raise RuntimeError("The folder picker is already open. It may be behind other windows.")
    try:
        chosen = _ask_for_folder()
    finally:
        _picker_lock.release()
    if not chosen:
        return {"added": None}
    add_folder(chosen)
    return {"added": chosen}


def add_folder(path: str) -> None:
    """Add a folder. A folder inside one already listed is refused; listed folders inside
    the new one are dropped, since scanning the new one covers them."""
    new = Path(path).resolve()
    folders = _load()
    for existing in folders:
        if new == Path(existing) or new.is_relative_to(existing):
            raise ValueError(f"{new} is already included in {existing}.")
    folders = [f for f in folders if not Path(f).is_relative_to(new)] + [str(new)]
    _save(sorted(folders, key=str.lower))


def remove_folder(path: str) -> None:
    folders = _load()
    if path not in folders:
        raise LookupError(f"{path} isn't in the list.")
    _save([f for f in folders if f != path])


def _ask_for_folder() -> str | None:
    """Show the Windows folder picker in front of other windows; the chosen path, or None."""
    import tkinter
    from tkinter import filedialog

    root = tkinter.Tk()
    root.withdraw()  # no empty main window, just the picker
    root.attributes("-topmost", True)  # in front of the browser
    try:
        chosen = filedialog.askdirectory(parent=root, title="Choose a folder of photos and videos", mustexist=True)
    finally:
        root.destroy()
    return str(Path(chosen)) if chosen else None  # tkinter gives forward slashes


def _load() -> list[str]:
    return load_settings().get(_SETTING, [])


def _save(folders: list[str]) -> None:
    settings = load_settings()
    settings[_SETTING] = folders
    save_settings(settings)
