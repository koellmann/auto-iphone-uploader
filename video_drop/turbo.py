"""Turbo: a proven flow runs with short pauses and without repeated checks.

There is no switch. A platform and account run in turbo after CLEAN_RUNS runs in a row finished
without a stop, on the same iOS and app versions. Any stop, or an update of iOS or of an app in
the flow, sends that platform and account back to the careful pace until it proves itself again.

Turbo never drops a check that decides what becomes public: the active account, the exact clip,
the first-frame cover, the approved text, who else gets the post, and the unconfirmed record
written before the final tap.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

CLEAN_RUNS = 3
PACE = 0.35
APPS = {"instagram": ("com.burbn.instagram", "com.burbn.basel"), "tiktok": ("com.zhiliaoapp.musically",),
        "youtube": ("com.google.ios.youtube",)}

_on = False
_still = False
_stumbled = False


def active() -> bool:
    return _on


def pause(seconds: float) -> None:
    """Let a tap land. Only for waits whose next step reads the screen, never for a blind one."""
    time.sleep(seconds * PACE if _on else seconds)


def trust_still_screen(still: bool = True) -> None:
    """The flow is on a screen that plays no video, so turbo skips the two-frame video test there."""
    global _still
    _still = still


def known_still() -> bool:
    return _on and _still


def stumbled() -> None:
    """The run needed a retry: finish it at the careful pace and do not count it as clean."""
    global _on, _stumbled
    _on, _stumbled = False, True


def versions(platform: str) -> str:
    """iOS and app versions this flow depends on; empty when they cannot be read, which means no turbo."""
    from .phone import device

    ios = device.ios_path()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def ask(*args: str) -> str:
        return subprocess.run([ios, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=20, creationflags=flags).stdout

    try:
        system = json.loads(ask("info"))["ProductVersion"]
        installed = {line.split()[0]: line.split()[-1] for line in ask("apps", "--list").splitlines() if line.split()}
        return " ".join([f"ios={system}", *(f"{app}={installed[app]}" for app in APPS[platform])])
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return ""


def _read(record: Path) -> dict:
    try:
        value = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@contextmanager
def session(state: Path, platform: str, account: str, *, live: bool):
    """One phone run: turbo when this flow has earned it, and its result counted either way."""
    global _on, _stumbled
    if not live:
        yield False
        return
    record = Path(state) / "turbo.json"
    key = f"{platform}:{account.lstrip('@').casefold()}"
    now = versions(platform)
    past = _read(record).get(key, {})
    clean = past.get("clean", 0) if now and past.get("versions") == now else 0
    _on, _stumbled = clean >= CLEAN_RUNS, False
    trust_still_screen(False)
    finished = False
    try:
        yield _on
        finished = True
    finally:
        _on = False
        trust_still_screen(False)
        saved = {**_read(record), key: {"clean": clean + 1 if finished and now and not _stumbled else 0, "versions": now}}
        temp = record.with_suffix(".tmp")
        temp.write_text(json.dumps(saved, indent=2), encoding="utf-8")
        os.replace(temp, record)
