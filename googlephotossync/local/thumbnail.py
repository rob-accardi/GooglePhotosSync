"""Thumbnails of local photos and videos, from Windows: the same pictures File Explorer shows.
When Windows has none (e.g. a video in a format it can't read, where File Explorer shows the
video player's logo instead), ffmpeg takes a frame from the video, if ffmpeg is installed.
Nothing is saved to disk either way.

pywin32 doesn't cover IShellItemImageFactory, so this calls it through ctypes. The result is a
BMP file, which browsers can show.
"""

import ctypes
import shutil
import struct
import subprocess
from ctypes import wintypes

_shell32 = ctypes.windll.shell32
_gdi32 = ctypes.windll.gdi32
_ole32 = ctypes.windll.ole32

# {bcc18b79-ba16-442f-80c4-8a59c30c463b}
_IID_IShellItemImageFactory = (ctypes.c_byte * 16)(
    *bytes.fromhex("798bc1bc16ba2f4480c48a59c30c463b"))
_SIIGBF_RESIZETOFIT = 0x0
_SIIGBF_BIGGERSIZEOK = 0x1
_SIIGBF_THUMBNAILONLY = 0x8  # fail rather than give the icon of the app that opens the file


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class _BITMAP(ctypes.Structure):
    _fields_ = [("bmType", ctypes.c_long), ("bmWidth", ctypes.c_long), ("bmHeight", ctypes.c_long),
                ("bmWidthBytes", ctypes.c_long), ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                ("bmBits", ctypes.c_void_p)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


def thumbnail(path: str, size: int = 400) -> tuple[bytes, str]:
    """The file's thumbnail, fitting in size×size, as (bytes, content type): from Windows, or else a
    frame taken by ffmpeg. Raises OSError if neither can make one."""
    try:
        return thumbnail_bmp(path, size), "image/bmp"
    except OSError as windows_error:
        ffmpeg = shutil.which("ffmpeg") or shutil.which(r"C:fmpeginfmpeg.exe")
        if not ffmpeg:
            raise
        scale = f"scale={size}:{size}:force_original_aspect_ratio=decrease"
        # a frame 1 second in (the first is often black); a clip shorter than that gives nothing, so then the first
        for seek in (["-ss", "1"], []):
            result = subprocess.run([ffmpeg, "-v", "error", *seek, "-i", path, "-frames:v", "1", "-vf", scale,
                                     "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                                    capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode == 0 and result.stdout:
                return result.stdout, "image/jpeg"
        raise windows_error


def thumbnail_bmp(path: str, size: int = 400) -> bytes:
    """The file's thumbnail as BMP bytes, fitting in size×size. Raises OSError if Windows can't make one."""
    _ole32.CoInitialize(None)
    factory = ctypes.c_void_p()
    hr = _shell32.SHCreateItemFromParsingName(ctypes.c_wchar_p(path), None, _IID_IShellItemImageFactory,
                                              ctypes.byref(factory))
    if hr != 0:
        raise OSError(f"Windows couldn't open the file (0x{hr & 0xFFFFFFFF:08X})")
    vtable = ctypes.cast(ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    get_image = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, _SIZE, ctypes.c_int,
                                   ctypes.POINTER(wintypes.HBITMAP))(vtable[3])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
    bitmap = wintypes.HBITMAP()
    try:
        hr = get_image(factory, _SIZE(size, size), _SIIGBF_RESIZETOFIT | _SIIGBF_THUMBNAILONLY, ctypes.byref(bitmap))
    finally:
        release(factory)
    if hr != 0:
        raise OSError(f"Windows couldn't make a thumbnail (0x{hr & 0xFFFFFFFF:08X})")
    try:
        return _to_bmp(bitmap)
    finally:
        _gdi32.DeleteObject(bitmap)


def _to_bmp(bitmap) -> bytes:
    info = _BITMAP()
    _gdi32.GetObjectW(bitmap, ctypes.sizeof(info), ctypes.byref(info))
    width, height = info.bmWidth, info.bmHeight
    header = _BITMAPINFOHEADER(biSize=ctypes.sizeof(_BITMAPINFOHEADER), biWidth=width, biHeight=-height,
                               biPlanes=1, biBitCount=32, biCompression=0)  # top-down, 32-bit
    pixels = ctypes.create_string_buffer(width * height * 4)
    dc = ctypes.windll.user32.GetDC(None)
    try:
        if not _gdi32.GetDIBits(dc, bitmap, 0, height, pixels, ctypes.byref(header), 0):
            raise OSError("Windows couldn't read the thumbnail")
    finally:
        ctypes.windll.user32.ReleaseDC(None, dc)
    data = bytes(header) + pixels.raw
    return struct.pack("<2sIHHI", b"BM", 14 + len(data), 0, 0, 14 + ctypes.sizeof(_BITMAPINFOHEADER)) + data
