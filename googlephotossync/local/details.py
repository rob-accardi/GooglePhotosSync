"""Reading a photo's or video's details through Windows' file properties: the same values
Explorer shows (length, "Media created", title...). Windows only.
"""

from dataclasses import dataclass
from datetime import datetime, timezone

from win32com.propsys import propsys, pscon

from . import other_tools

VIDEO_TYPES = {".mp4", ".m4v", ".mov", ".avi", ".wmv", ".mpg", ".mpeg", ".mts", ".m2ts", ".3gp", ".mkv", ".webm"}
PHOTO_TYPES = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".tif", ".tiff", ".bmp", ".webp", ".dng"}

# Windows gives most video formats as a 4-letter code (System.Video.FourCC). Some have none
# and only a format ID (System.Video.Compression); these are the ones seen so far.
_FORMAT_IDS = {
    "{E06D8026-DB46-11CF-B4D1-00805F6CBBEA}": "MPG2",
    # Windows gives this vague ID for the MJPEG clips from Nikon cameras saved as .mp4
    "{6D703476-767A-494D-B478-F29D25DC9037}": "MJPG",
}


@dataclass
class FileDetails:
    """What Windows knows about a file beyond its size and date modified."""
    media_created: str | None = None  # ISO, UTC: "Media created" for videos, "Date taken" for photos
    duration_ms: int | None = None    # videos only
    video_format: str | None = None   # e.g. HEVC, H264, MPG2
    width: int | None = None
    height: int | None = None
    title: str | None = None          # where Google's description is copied to
    comment: str | None = None


def kind_of(suffix: str) -> str | None:
    """"photo", "video", or None for a file type that isn't scanned."""
    suffix = suffix.lower()
    return "video" if suffix in VIDEO_TYPES else "photo" if suffix in PHOTO_TYPES else None


def read_details(path: str, kind: str) -> FileDetails:
    """Raises an error (pywintypes.com_error) if Windows can't open the file's properties.
    The calling thread must have called pythoncom.CoInitialize()."""
    store = propsys.SHGetPropertyStoreFromParsingName(path)

    def get(key):
        try:
            value = store.GetValue(key).GetValue()
        except Exception:
            return None
        return None if value in ("", 0) else value

    details = _windows_details(get, kind)
    del store  # Windows keeps the file locked while this is held
    misread = other_tools.windows_misreads_title(path)
    if (other_tools.handles(path) or kind == "video") and (misread or not (details.media_created and details.title)):
        # a file type Windows can't read these from, or a video it couldn't (see other_tools.py)
        other = other_tools.read(path, kind)
        details.media_created = details.media_created or other["media_created"]
        details.title = (other["title"] or details.title) if misread else (details.title or other["title"])
    return details


def _windows_details(get, kind: str) -> FileDetails:
    if kind == "video":
        duration = get(pscon.PKEY_Media_Duration)  # in units of 100 nanoseconds
        return FileDetails(
            media_created=_iso(get(pscon.PKEY_Media_DateEncoded)),
            duration_ms=duration // 10_000 if duration else None,
            video_format=_video_format(get(pscon.PKEY_Video_FourCC), get(pscon.PKEY_Video_Compression)),
            width=get(pscon.PKEY_Video_FrameWidth),
            height=get(pscon.PKEY_Video_FrameHeight),
            title=get(pscon.PKEY_Title),
            comment=get(pscon.PKEY_Comment),
        )
    return FileDetails(
        media_created=_iso(get(pscon.PKEY_Photo_DateTaken)),
        width=get(pscon.PKEY_Image_HorizontalSize),
        height=get(pscon.PKEY_Image_VerticalSize),
        title=get(pscon.PKEY_Title),
        comment=get(pscon.PKEY_Comment),
    )


def _video_format(fourcc, format_id) -> str | None:
    if isinstance(fourcc, int):
        return fourcc.to_bytes(4, "little").decode("latin-1").strip("\0 ").upper() or None
    return _FORMAT_IDS.get(str(format_id).upper()) if format_id else None


def _iso(value) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")
