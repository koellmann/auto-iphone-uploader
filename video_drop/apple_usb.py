"""Apple's USB program on Windows can lose a phone that Windows still has on the bus.

After a short USB drop the phone re-enumerates within a second, but Apple's program keeps its
old device table and never lists it again. The Microsoft Store version ("Apple Devices") has no
Windows service: its AppleMobileDeviceProcess runs as the signed-in user, so restarting it needs
no administrator rights and makes it read the bus afresh.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

from . import win_process

IPHONE = "USB\\VID_05AC&PID_12A8\\"
PROCESS = "AppleMobileDeviceProcess.exe"
PACKAGE = "AppleInc.AppleDevices_nzyj5cx40ttqa"
APP = f"shell:AppsFolder\\{PACKAGE}!App"
SERVICE = "Apple Mobile Device Service"
DISABLED = 22  # Windows' problem code for a device switched off in Device Manager
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def has_service() -> bool:
    """Is Apple's program the Windows service (iTunes, older Apple Devices)? It needs administrator rights to restart."""
    if sys.platform != "win32":
        return False
    import winreg
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, f"SYSTEM\\CurrentControlSet\\Services\\{SERVICE}"))
        return True
    except OSError:
        return False


def store_version() -> bool:
    """Is Apple's program the Microsoft Store one, which this user may restart?"""
    local = os.environ.get("LOCALAPPDATA")
    return sys.platform == "win32" and bool(local) and (Path(local) / "Packages" / PACKAGE).is_dir()


def windows_sees_phone(udid: str | None = None) -> bool | None:
    """Is this iPhone (any iPhone without a ``udid``) on the USB bus right now? None when Windows cannot be asked."""
    nodes = _phone_nodes(udid)
    return None if nodes is None else bool(nodes)


def phone_disabled(udid: str | None = None) -> bool:
    """Is the iPhone plugged in but switched off in Windows (Device Manager's "disabled")? Read-only."""
    cm = ctypes.windll.cfgmgr32 if sys.platform == "win32" else None
    for node in _phone_nodes(udid) or []:
        instance, status, problem = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_ulong()
        if cm.CM_Locate_DevNodeW(ctypes.byref(instance), node, 0) == 0 \
                and cm.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), instance, 0) == 0 \
                and problem.value == DISABLED:
            return True
    return False


def _phone_nodes(udid: str | None) -> list[str] | None:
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
    return [node for node in ids[:size.value].split("\0") if node.upper().startswith(wanted)]


def _pids() -> set[int]:
    return {pid for pid, name in win_process.listing().items() if name == PROCESS.lower()}


def running() -> bool:
    """Does the Store version's USB process run?"""
    return bool(_pids())


def _launch() -> None:
    """The packaged launcher starts the USB process without a window."""
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Start-Process (Join-Path (Get-AppxPackage AppleInc.AppleDevices).InstallLocation "
                    "'AppleMobileDeviceLauncher.exe')"], capture_output=True, timeout=20, creationflags=NO_WINDOW)


def restart(wait: float = 8.0, *, stopped: bool = False) -> str:
    """Restart the Store version's USB process, or start it when it is not running.

    ``stopped``: something else already stopped it."""
    old = _pids()
    if not old and not stopped and not store_version():
        return f"{PROCESS} is not running (not the Microsoft Store version); nothing restarted"
    for pid in old:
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
