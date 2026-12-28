"""Posts that still have to go out: kept on disk, tried again later, never twice.

An entry is written before a run touches the phone and removed once its platform has its final
tap, so a run cut off by a restart of the server or the PC goes on by itself. Only a destination
the store still calls pending is ever started again, with the exact text approved when the owner
pressed the button. A stop only the owner can clear waits for the owner; everything else gets a
few later tries, further and further apart.

This module only decides and remembers. The server runs the phone (server.retry_tick).
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path

from . import repair

FILE = "retry-queue.json"
DELAYS = (5, 15, 45, 120)  # minutes before each later try
SOON = timedelta(minutes=2)  # the wait was for the link or for the owner's own use of the phone
GIVE_UP = timedelta(hours=12)  # after this a post would surprise the owner
_lock = threading.RLock()


def _key(release_id: int, platform: str) -> str:
    return f"{release_id}:{platform}"


def _load(state: Path) -> dict:
    try:
        data = json.loads((Path(state) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(state: Path, data: dict) -> None:
    path = Path(state) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, path)


def entries(state: Path) -> list[dict]:
    with _lock:
        return list(_load(state).values())


def begin(state: Path, release: dict, mode: str, platforms: list[str], now: datetime, *,
          single: bool = False, again: bool = False) -> None:
    """Remember what this run is about to post. ``again``: it is a later try of the same request."""
    revisions = {d["platform"]: d["revision_hash"] for d in release["destinations"]}
    with _lock:
        data = _load(state)
        for platform in platforms:
            old = data.get(_key(release["id"], platform)) if again else None
            data[_key(release["id"], platform)] = {
                "releaseId": release["id"], "platform": platform, "mode": mode, "single": single,
                "revision": revisions[platform], "since": now.isoformat(), "tries": 0, "why": "",
                **(old or {}), "waits": "restart", "nextAt": now.isoformat()}
        _save(state, data)


def settled(state: Path, release_id: int, platform: str) -> None:
    """The platform has its final tap, or the request is gone or cancelled: nothing is ever started again."""
    with _lock:
        data = _load(state)
        if data.pop(_key(release_id, platform), None) is not None:
            _save(state, data)


def stopped(state: Path, release_id: int, platform: str, exc: Exception, now: datetime, *,
            started: bool = True) -> dict | None:
    """Decide what a stop before the final tap means. ``started``: the platform's app was reached,
    so the stop uses up one of the later tries. A lost phone never does: it only makes the next
    try come later. Returns the entry, None when there is none."""
    with _lock:
        data = _load(state)
        entry = data.get(_key(release_id, platform))
        if entry is None:
            return None
        kind = repair.cause(exc)
        entry["why"] = repair.plain(exc)
        waiting_only = kind == "in use" or kind == "link" and not started
        dropped = kind == "link" and started
        entry["drops"] = entry.get("drops", 0) + dropped
        entry["tries"] += not (waiting_only or dropped)
        if (kind in ("owner", "bug") or entry["tries"] > len(DELAYS)
                or now - datetime.fromisoformat(entry["since"]) > GIVE_UP):
            entry["waits"], entry["nextAt"] = "owner", ""
        else:
            entry["waits"] = {"in use": "free", "link": "time" if started else "link"}.get(kind, "time")
            count = min(entry["drops"], len(DELAYS)) if dropped else entry["tries"]
            delay = SOON if waiting_only else timedelta(minutes=DELAYS[count - 1])
            entry["nextAt"] = (now + delay).isoformat()
        _save(state, data)
        return entry


def due(state: Path, now: datetime) -> list[dict]:
    """Entries to start now, the longest waiting release first."""
    ready = [e for e in entries(state) if e["waits"] != "owner" and datetime.fromisoformat(e["nextAt"]) <= now]
    return sorted(ready, key=lambda e: (e["since"], e["releaseId"]))


def expired(entry: dict, now: datetime) -> bool:
    return entry["waits"] != "owner" and now - datetime.fromisoformat(entry["since"]) > GIVE_UP


def note(entry: dict, zone) -> str:
    """The one plain line the owner sees for a waiting entry."""
    why = entry["why"]
    if entry["waits"] == "owner":
        return f"{why[:1].upper()}{why[1:]}."
    if entry["waits"] == "restart":
        return "Goes on by itself in a moment."
    if entry["waits"] == "free":
        return "Goes on by itself when the iPhone is free."
    if entry["waits"] == "link":
        if why.startswith("the iPhone's connection"):
            return "Goes on by itself when the iPhone is connected again."
        return f"{why[:1].upper()}{why[1:]}. Then it goes on by itself."
    at = datetime.fromisoformat(entry["nextAt"]).astimezone(zone)
    return f"Will try again at {at.strftime('%I:%M %p').lstrip('0')}: {why}."
