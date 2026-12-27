"""Apple's USB program on Windows can lose a phone that Windows still has on the bus.

After a short USB drop the phone re-enumerates within a second, but Apple's program keeps its
old device table and never lists it again. The Microsoft Store version ("Apple Devices") has no
Windows service: its AppleMobileDeviceProcess runs as the signed-in user, so restarting it needs
no administrator rights and makes it read the bus afresh.
"""
from __future__ import annotations

import ctypes
import subprocess
import sys
import time

IPHONE = "USB\\VID_05AC&PID_12A8\\"
PROCESS = "AppleMobileDeviceProcess.exe"
APP = "shell:AppsFolder\\AppleInc.AppleDevices_nzyj5cx40ttqa!App"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def windows_sees_phone(udid: str | None = None) -> bool | None:
    """Is this iPhone (any iPhone without a ``udid``) on the USB bus right now? None when Windows cannot be asked."""
    if sys.platform != "win32":
        return None
    enumerator_present = 0x1 | 0x100  # CM_GETIDLIST_FILTER_ENUMERATOR | CM_GETIDLIST_FILTER_PRESENT
    cm, size = ctypes.windll.cfgmgr32, ctypes.c_ulong()
    if cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), IPHONE.rstrip("\\"), enumerator_present) != 0:
        return None
    ids = ctypes.create_unicode_buffer(size.value + 1)
    if cm.CM_Get_Device_ID_ListW(IPHONE.rstrip("\\"), ids, size.value, enumerator_present) != 0:
        return None
    wanted = (IPHONE + (udid or "").replace("-", "")).upper()
    return any(node.upper().startswith(wanted) for node in ids[:size.value].split("\0") if node)


def _pids() -> set[int]:
    listing = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {PROCESS}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW).stdout
    return {int(line.split('","')[1]) for line in listing.splitlines() if line.startswith(f'"{PROCESS}"')}


def _launch() -> None:
    """The packaged launcher starts the USB process without a window."""
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Start-Process (Join-Path (Get-AppxPackage AppleInc.AppleDevices).InstallLocation "
                    "'AppleMobileDeviceLauncher.exe')"], capture_output=True, timeout=20, creationflags=NO_WINDOW)


def restart(wait: float = 8.0, *, stopped: bool = False) -> str:
    """Restart the Store version's USB process. ``stopped``: something else already stopped it."""
    old = _pids()
    if stopped and not old:
        old = {0}
    if not old:
        return f"{PROCESS} is not running (not the Microsoft Store version); nothing restarted"
    for pid in old - {0}:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=10, creationflags=NO_WINDOW)
    for starter in ("its launcher", "the Apple Devices app"):
        if starter == "its launcher":
            _launch()
        else:
            subprocess.run(["explorer.exe", APP], timeout=10, creationflags=NO_WINDOW)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            time.sleep(0.5)
            if _pids() - old:
                return f"{PROCESS} restarted by {starter}"
    return f"{PROCESS} was stopped and did not start again; open the Apple Devices app"
