"""Operator account targets kept in ignored local state, outside public code."""

from __future__ import annotations

import json
from pathlib import Path


PLATFORMS = ("youtube", "instagram", "facebook", "threads", "tiktok")


class Targets(dict):
    """The default account of each platform, plus every account a release may name in ``allowed``."""

    def __init__(self, allowed: dict[str, list[str]]):
        super().__init__({platform: names[0] for platform, names in allowed.items()})
        self.allowed = allowed


def load_targets(state_dir: Path) -> dict[str, str]:
    """Read accounts.json. A platform holds one account or a list; the first fills new drafts."""
    path = state_dir / "accounts.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Local accounts.json must map platform names to account strings")
    allowed = {}
    for key, value in data.items():
        names = value if isinstance(value, list) else [value]
        if key not in PLATFORMS or any(not isinstance(name, str) for name in names):
            raise ValueError("Local accounts.json must map platform names to account strings")
        names = [name.strip() for name in names if name.strip()]
        if names:
            allowed[key] = names
    return Targets(allowed)


def same_account(saved: str, target: str) -> bool:
    """Handles match without regard to case or a leading "@" ("deutschmark" is "@DeutschMark")."""
    return saved.strip().lstrip("@").casefold() == target.strip().lstrip("@").casefold()


def require_target(targets: dict[str, str], platform: str, saved_account: str) -> str:
    """The configured account the release names; any other account is refused."""
    default = targets.get(platform, "").strip()
    if not default:
        raise ValueError(f"Set the {platform} target in local accounts.json before phone preparation")
    for name in getattr(targets, "allowed", {}).get(platform, [default]):
        if same_account(saved_account, name):
            return name
    raise ValueError(f"Saved {platform} account differs from local accounts.json; review the account and confirm again")
