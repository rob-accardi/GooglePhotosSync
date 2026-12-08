"""Converting between UTC and this computer's clock time with the daylight saving rules of the year in
question, the way Windows does when it reads or writes a photo's date taken.

Python's datetime.astimezone() on Windows uses this year's rules for every year, so for a date near
a past changeover (e.g. 8:00 on April 4, 1992, before that year's switch on April 5) it's an hour off
from what Windows reads. These call Windows' own conversions instead.
"""

import ctypes
from ctypes import wintypes
from datetime import datetime, timezone

_kernel32 = ctypes.windll.kernel32


class _SYSTEMTIME(ctypes.Structure):
    _fields_ = [(name, wintypes.WORD) for name in
                ("wYear", "wMonth", "wDayOfWeek", "wDay", "wHour", "wMinute", "wSecond", "wMilliseconds")]


class _DYNAMIC_TIME_ZONE_INFORMATION(ctypes.Structure):
    _fields_ = [("Bias", wintypes.LONG), ("StandardName", wintypes.WCHAR * 32), ("StandardDate", _SYSTEMTIME),
                ("StandardBias", wintypes.LONG), ("DaylightName", wintypes.WCHAR * 32),
                ("DaylightDate", _SYSTEMTIME), ("DaylightBias", wintypes.LONG),
                ("TimeZoneKeyName", wintypes.WCHAR * 128), ("DynamicDaylightTimeDisabled", wintypes.BOOLEAN)]


def _zone() -> _DYNAMIC_TIME_ZONE_INFORMATION:
    zone = _DYNAMIC_TIME_ZONE_INFORMATION()
    _kernel32.GetDynamicTimeZoneInformation(ctypes.byref(zone))
    return zone


def _to_systemtime(value: datetime) -> _SYSTEMTIME:
    return _SYSTEMTIME(value.year, value.month, 0, value.day, value.hour, value.minute, value.second, 0)


def _from_systemtime(st: _SYSTEMTIME) -> datetime:
    return datetime(st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond)


def local_to_utc(clock: datetime) -> datetime:
    """A clock time on this computer (no time zone) as a UTC moment."""
    out = _SYSTEMTIME()
    if not _kernel32.TzSpecificLocalTimeToSystemTimeEx(ctypes.byref(_zone()), ctypes.byref(_to_systemtime(clock)),
                                                       ctypes.byref(out)):
        return clock.astimezone(timezone.utc)  # e.g. a year Windows can't convert; Python's answer is close
    return _from_systemtime(out).replace(tzinfo=timezone.utc)


def utc_to_local(moment: datetime) -> datetime:
    """A moment as this computer's clock time then (no time zone)."""
    utc = moment.astimezone(timezone.utc).replace(tzinfo=None)
    out = _SYSTEMTIME()
    if not _kernel32.SystemTimeToTzSpecificLocalTimeEx(ctypes.byref(_zone()), ctypes.byref(_to_systemtime(utc)),
                                                       ctypes.byref(out)):
        return moment.astimezone().replace(tzinfo=None)
    return _from_systemtime(out)
