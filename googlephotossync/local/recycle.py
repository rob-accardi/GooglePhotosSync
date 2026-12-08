"""Moving a file to the Recycle Bin, so it can be restored."""

from win32com.shell import shell, shellcon


def recycle(path: str) -> None:
    """Raises OSError if Windows couldn't move it."""
    flags = shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI
    result, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, path, None, flags, None, None))
    if result or aborted:
        raise OSError(f"Windows error {result:#x}" if result else "Windows stopped it.")
