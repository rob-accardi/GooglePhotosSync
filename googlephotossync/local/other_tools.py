"""Reading and writing a file's date and title with ffmpeg (videos) and ExifTool (photos), for the
file types Windows can't save them in, or saves them where Windows itself can't read them back:

- videos: AVI, MKV, WEBM. Windows reads their title but not their date. ffmpeg can't change a
  video in place, so it writes a copy with the details added (video and sound copied as they
  are, not re-encoded), which then replaces the original. An AVI holds only a day, no time.
- photos: GIF, PNG, WEBP, HEIC. Windows reads a PNG's or WEBP's date, but none of their titles
  and nothing in a GIF.

Both programs are found on the PATH (or where ffmpeg is usually put); without them these file types
are left as they are, and the reason is shown.
"""

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .clock import local_to_utc, utc_to_local

VIDEO_TYPES = {".avi", ".mkv", ".webm"}
PHOTO_TYPES = {".gif", ".png", ".webp", ".heic", ".heif"}
DAY_ONLY_TYPES = {".avi"}  # files that hold a date with no time

_NO_WINDOW = subprocess.CREATE_NO_WINDOW


def handles(path: str) -> bool:
    return Path(path).suffix.lower() in VIDEO_TYPES | PHOTO_TYPES


def windows_misreads_title(path: str) -> bool:
    """An AVI's title doesn't say how its letters are stored, and Windows guesses wrong for
    accented ones (é shows as Ã©), so the title ffprobe reads is the right one."""
    return Path(path).suffix.lower() == ".avi"


def _program(name: str) -> str | None:
    return shutil.which(name) or (str(p) if (p := Path(r"C:\ffmpeg\bin") / f"{name}.exe").exists() else None)


def read(path: str, kind: str) -> dict:
    """{"media_created": ISO UTC or None, "title": str or None}, from the file itself. Any video can be
    read this way: Windows can't read some MP4 files (e.g. ones holding MPEG-2 video) either."""
    suffix = Path(path).suffix.lower()
    try:
        if kind == "video":
            return _read_video(path, suffix)
        if suffix in PHOTO_TYPES:
            return _read_photo(path)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {"media_created": None, "title": None}


def _read_video(path: str, suffix: str) -> dict:
    ffprobe = _program("ffprobe")
    if not ffprobe:
        return {"media_created": None, "title": None}
    result = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format_tags", "-of", "json", path],
                            capture_output=True, timeout=60, creationflags=_NO_WINDOW)
    tags = {k.lower(): v for k, v in json.loads(result.stdout or "{}").get("format", {}).get("tags", {}).items()}
    created = None
    if tags.get("creation_time"):
        created = _utc(datetime.fromisoformat(tags["creation_time"].replace("Z", "+00:00")))
    elif suffix in DAY_ONLY_TYPES and (day := tags.get("date") or tags.get("icrd")):
        created = _utc(local_to_utc(datetime.fromisoformat(day[:10])))  # midnight on this computer
    return {"media_created": created, "title": tags.get("title") or None}


def _read_photo(path: str) -> dict:
    exiftool = _program("exiftool")
    if not exiftool:
        return {"media_created": None, "title": None}
    result = subprocess.run([exiftool, "-j", "-charset", "filename=utf8", "-d", "%Y-%m-%dT%H:%M:%S",
                             "-DateTimeOriginal", "-PNG:CreationTime", "-XMP:CreateDate", "-Title", "-XPTitle", path],
                            capture_output=True, timeout=60, creationflags=_NO_WINDOW)
    tags = (json.loads(result.stdout.decode("utf-8") or "[{}]") or [{}])[0]
    clock = next((str(tags[k]) for k in ("DateTimeOriginal", "CreationTime", "CreateDate") if tags.get(k)), None)
    created = None
    if clock:
        try:
            created = _utc(local_to_utc(datetime.fromisoformat(clock[:19])))  # a clock time on this computer
        except ValueError:
            pass
    title = tags.get("Title") or tags.get("XPTitle")
    return {"media_created": created, "title": str(title) if title else None}


def write(path: str, kind: str, moment: datetime | None, title: str | None) -> None:
    """Save the date (a moment in time; None to leave it) and title (None to leave it).
    Raises RuntimeError with the reason if it can't."""
    if Path(path).suffix.lower() in VIDEO_TYPES:
        _write_video(path, moment, title)
    else:
        _write_photo(path, moment, title)


def _write_video(path: str, moment: datetime | None, title: str | None) -> None:
    ffmpeg = _program("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg isn't installed.")
    suffix = Path(path).suffix.lower()
    details = []
    if moment:
        details += (["-metadata", f"ICRD={utc_to_local(moment).date().isoformat()}"] if suffix in DAY_ONLY_TYPES
                    else ["-metadata", f"creation_time={moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"])
    if title:
        details += ["-metadata", f"title={title}"]
    copy = str(Path(path).with_name(Path(path).stem + ".copying-details" + Path(path).suffix))
    errors = []
    # every stream first; some files have extra streams ffmpeg can't copy, so then just video, sound and subtitles
    for streams in (["-map", "0"], ["-map", "0:v", "-map", "0:a?", "-map", "0:s?"]):
        result = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", path, *streams, "-c", "copy", "-map_metadata", "0",
                                 *details, copy], capture_output=True, timeout=1800, creationflags=_NO_WINDOW)
        if result.returncode == 0 and os.path.getsize(copy) > 0:
            os.replace(copy, path)
            return
        errors.append(result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["ffmpeg failed"])
    if os.path.exists(copy):
        os.remove(copy)
    raise RuntimeError(errors[-1][0])


def _write_photo(path: str, moment: datetime | None, title: str | None) -> None:
    exiftool = _program("exiftool")
    if not exiftool:
        raise RuntimeError("ExifTool isn't installed.")
    args = ["-overwrite_original", "-m", "-ec"]  # -ec: "\\n" in a value is a new line
    if moment:
        clock = utc_to_local(moment).strftime("%Y:%m:%d %H:%M:%S")  # photos hold a clock time on this computer
        args += [f"-DateTimeOriginal={clock}", f"-XMP-exif:DateTimeOriginal={clock}", f"-XMP-xmp:CreateDate={clock}"]
        if Path(path).suffix.lower() == ".png":
            args.append(f"-PNG:CreationTime={clock}")  # the one Windows reads
    if title:
        title = title.replace("\\", "\\\\").replace("\r\n", "\n").replace("\n", "\\n")
        args += [f"-XMP-dc:Title={title}", f"-EXIF:XPTitle={title}"]
    # the arguments go in a file so a title in any language arrives intact
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as f:
        f.write("\n".join([*args, path]))
    try:
        result = subprocess.run([exiftool, "-charset", "filename=utf8", "-@", f.name],
                                capture_output=True, timeout=120, creationflags=_NO_WINDOW)
    finally:
        os.remove(f.name)
    if result.returncode != 0:
        lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(lines[-1] if lines else "ExifTool failed")


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")
