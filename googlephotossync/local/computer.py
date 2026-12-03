"""Which computer this is, for tagging local files, pairs and scans with it.

The tag is the ID Windows gives each installation (MachineGuid). Unlike the computer's name, it
stays the same when the computer is renamed; it only changes if Windows is reinstalled. The name
is saved alongside it in the computers table, for people reading the database.
"""

import functools
import socket
import winreg


@functools.cache
def computer_id() -> str:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                        access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        return winreg.QueryValueEx(key, "MachineGuid")[0]


def computer_name() -> str:
    return socket.gethostname()
