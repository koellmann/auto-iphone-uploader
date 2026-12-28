"""What a run changed in the iPhone's own settings, kept until each one is put back.

Written before the tap that makes the change, so a lost link, a crash or a restart of this PC
still leaves a record of what the owner had. A later run, or the server once the phone is free,
restores it (video_drop/phone_focus.restore_left).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

FILE = "phone-restore.json"
AWAKE = ("lowPower", "autoLock")
CONTROL_CENTER = ("dnd", "rotation")


def _read(state: Path) -> dict:
    try:
        data = json.loads((Path(state) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def waiting(state: Path) -> bool:
    return bool(_read(state))


class Changes:
    """One guard's part of the record; in memory only when no run is recorded (``state`` None)."""

    def __init__(self, state: Path | None, keys: tuple[str, ...]):
        self.state, self.keys = state, keys
        self.values = {k: v for k, v in _read(state).items() if k in keys} if state is not None else {}

    def note(self, key: str, was) -> None:
        """``was`` is what the owner had. An older value still waiting to be put back wins."""
        if key not in self.values:
            self.values[key] = was
            self._save()

    def done(self, key: str) -> None:
        if self.values.pop(key, None) is not None:
            self._save()

    def _save(self) -> None:
        if self.state is None:
            return
        path = Path(self.state) / FILE
        data = {k: v for k, v in _read(self.state).items() if k not in self.keys} | self.values
        if data:
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(temp, path)
        else:
            path.unlink(missing_ok=True)
