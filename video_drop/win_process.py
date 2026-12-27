"""Ask Windows about processes without starting one.

The link supervisor looks at its go-ios processes every few seconds. Each `tasklist` it used to spawn
for that takes 50-100 ms on an idle PC and many seconds on a loaded one, which made a healthy link look
silent. These calls answer in microseconds whatever the load.
"""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

QUERY_LIMITED = 0x1000
STILL_ACTIVE = 259
ACCESS_DENIED = 5
SNAP_PROCESS = 0x2
EPOCH_OFFSET = 11644473600  # seconds from 1601 (FILETIME) to 1970


class _Entry(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                ("name", wintypes.WCHAR * 260)]


def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                  ctypes.POINTER(wintypes.DWORD))
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_Entry))
    return kernel


def image(pid: int) -> str:
    """The running process's file name in lower case; '' when no such process runs."""
    if pid <= 0:
        return ""
    if sys.platform != "win32":
        try:
            return Path(f"/proc/{pid}/comm").read_text().strip().lower()
        except OSError:
            return ""
    kernel = _kernel()
    handle = kernel.OpenProcess(QUERY_LIMITED, False, pid)
    if not handle:
        # Another account's process: it runs, and only the process list may name it.
        return listing().get(pid, "") if ctypes.get_last_error() == ACCESS_DENIED else ""
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != STILL_ACTIVE:
            return ""
        buffer, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return os.path.basename(buffer.value).lower()
    finally:
        kernel.CloseHandle(handle)


def listing() -> dict[int, str]:
    """{pid: file name in lower case} of every running process."""
    if sys.platform != "win32":
        return {}
    kernel = _kernel()
    snapshot = kernel.CreateToolhelp32Snapshot(SNAP_PROCESS, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return {}
    found, entry = {}, _Entry()
    entry.size = ctypes.sizeof(_Entry)
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.pid] = entry.name.lower()
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def started_at(pid: int) -> float | None:
    """When the process started, in seconds since 1970; None when Windows does not say."""
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel = _kernel()
    handle = kernel.OpenProcess(QUERY_LIMITED, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
            return None
        return ((times[0].dwHighDateTime << 32) + times[0].dwLowDateTime) / 1e7 - EPOCH_OFFSET
    finally:
        kernel.CloseHandle(handle)
