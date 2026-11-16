"""Spots the owner showed the app after a step could not find its control.

When a flow cannot find a control it stops and saves the phone's screen with a missing.json
(flow, stage, label). The owner clicks the right spot on that screenshot; the spot is kept here as
fractions of the screen, keyed by flow/stage/label, and the shared tap step presses it the next
time that same control is missing. A final submit control is never taught or pressed this way.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

FILE = "taught-taps.json"
MAX_ENTRIES = 200
MAX_BYTES = 128 * 1024
MAX_TEXT = 120
FAILURE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")

# Every label a flow uses for its one final tap: "Upload Short" (YouTube, scripts/phone_youtube.py),
# "Share" and "Schedule" (Instagram's composer button, scripts/phone_instagram.py), "Post" (TikTok and
# Threads, scripts/phone_tiktok.py, scripts/phone_threads.py). The rest guard the same kind of button.
FINAL_TAP_LABELS = frozenset({"upload short", "share", "schedule", "post", "post now", "publish", "send", "reply"})

# Where the running flow stopped; set by the shared stage() and wait() helpers.
STAGE = ""
LAST_MISSING: dict | None = None


class TaughtTapError(ValueError):
    pass


def is_final(label: str) -> bool:
    return str(label).strip().casefold() in FINAL_TAP_LABELS


def missing_control(flow: str, stage: str, label: str, screen: dict | None) -> dict:
    found = {"flow": flow, "stage": stage, "label": label}
    if screen:
        found["screen"] = {"width": screen["width"], "height": screen["height"]}
    return found


def key(flow: str, stage: str, label: str) -> str:
    return f"{flow}/{stage}/{label}"


def _text(value, name: str, *, required: bool) -> str:
    if not isinstance(value, str):
        raise TaughtTapError(f"{name} must be text")
    value = value.strip()
    if (required and not value) or len(value) > MAX_TEXT or any(ord(ch) < 32 for ch in value):
        raise TaughtTapError(f"{name} is not valid")
    return value


def _fraction(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise TaughtTapError(f"{name} must be between 0 and 1")
    return float(value)


def load(state: Path) -> dict:
    try:
        data = json.loads((Path(state) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(state: Path, data: dict) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=1)
    if len(data) > MAX_ENTRIES or len(text.encode("utf-8")) > MAX_BYTES:
        raise TaughtTapError("Too many saved spots. Remove some in Settings first.")
    Path(state).mkdir(parents=True, exist_ok=True)
    path = Path(state) / FILE
    temp = path.with_suffix(".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def record(state: Path, flow, stage, label, x, y) -> dict:
    flow, stage, label = _text(flow, "flow", required=True), _text(stage, "stage", required=False), _text(label, "label", required=True)
    if is_final(label):
        raise TaughtTapError(f"{label} sends the post, so the app will not tap it from a saved spot. Tap it yourself.")
    entry = {"flow": flow, "stage": stage, "label": label, "x": _fraction(x, "x"), "y": _fraction(y, "y"),
             "savedAt": datetime.now(timezone.utc).isoformat()}
    data = load(state)
    data[key(flow, stage, label)] = entry
    _save(state, data)
    return entry


def forget(state: Path, flow, stage, label) -> bool:
    flow, stage, label = _text(flow, "flow", required=True), _text(stage, "stage", required=False), _text(label, "label", required=True)
    data = load(state)
    if data.pop(key(flow, stage, label), None) is None:
        return False
    _save(state, data)
    return True


def lookup(state: Path, flow: str, stage: str, label: str) -> dict | None:
    if not flow or is_final(label):
        return None
    entry = load(state).get(key(flow, stage, label))
    try:
        if isinstance(entry, dict):
            _fraction(entry.get("x"), "x"), _fraction(entry.get("y"), "y")
            return entry
    except TaughtTapError:
        pass
    return None


def listing(state: Path) -> list[dict]:
    return sorted((e for e in load(state).values() if isinstance(e, dict)),
                  key=lambda e: (str(e.get("flow")), str(e.get("stage")), str(e.get("label"))))


def failures_dir(state: Path) -> Path:
    return Path(state) / "failures"


def latest_failure(state: Path) -> dict | None:
    """The newest capture that recorded a missing control, with the URL of its screenshot."""
    root = failures_dir(state)
    try:
        folders = sorted((p for p in root.iterdir() if (p / "missing.json").is_file() and (p / "screen.png").is_file()),
                         key=lambda p: p.name, reverse=True)
    except OSError:
        return None
    for folder in folders:
        try:
            missing = json.loads((folder / "missing.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(missing, dict) and all(isinstance(missing.get(k), str) for k in ("flow", "stage", "label")):
            return {"id": folder.name, "flow": missing["flow"], "stage": missing["stage"], "label": missing["label"],
                    "final": is_final(missing["label"]), "screen": missing.get("screen"),
                    "image": f"/api/failures/{folder.name}/screen.png"}
    return None


def failure_screen(state: Path, failure_id: str) -> Path | None:
    """The screenshot file, only when it lies directly inside .state/failures."""
    if not isinstance(failure_id, str) or not FAILURE_ID.fullmatch(failure_id):
        return None
    root = failures_dir(state).resolve()
    path = (root / failure_id / "screen.png").resolve()
    if path.parent.parent != root or not path.is_file():
        return None
    return path
