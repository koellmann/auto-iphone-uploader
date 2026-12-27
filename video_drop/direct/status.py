"""What the setup page and ``scripts/direct_upload.py status`` show for each account."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import direct_route
from ..accounts import load_targets, same_account
from ..setup_check import item
from . import http
from .provider import DirectError
from .runner import CLIENT_KINDS, NAMES, Ledger, connect, database
from .vault import Vault

LEFT_TTL = timedelta(minutes=10)
# Instagram answers this over the network, and the setup page asks every few seconds.
_LEFT: dict[tuple[str, str], tuple[datetime, int]] = {}


def accounts(state: Path, vault: Vault | None = None, **options) -> list[dict]:
    """One row per YouTube and Instagram account in accounts.json. Never contains a token."""
    vault = vault or Vault()
    targets = load_targets(Path(state))
    allowed = getattr(targets, "allowed", {})
    now = datetime.now(timezone.utc)
    rows = []
    with database(state) as store:
        routes, ledger = direct_route.accounts(store.db), Ledger(store.db)
        for platform in direct_route.MODES:
            for name in allowed.get(platform) or [""]:
                row = {"platform": platform, "account": name, "connected": False, "missing": "", "uploadsLeft": None,
                       "direct": any(same_account(name, saved) for saved in routes.get(platform, []))}
                rows.append(row)
                if not name:
                    row["missing"] = f"No {NAMES[platform]} account in accounts.json"
                    continue
                try:
                    record = vault.account(platform, name)
                except ValueError as exc:
                    row["missing"] = str(exc)
                    continue
                if record is None:
                    row["missing"] = ("sign in" if vault.client(CLIENT_KINDS[platform]) else
                                      "your own developer app and a sign-in")
                    continue
                if record.get("problem"):
                    row["missing"] = record["problem"]
                    continue
                row["connected"] = True
                row["signInEnds"] = record.get("ends", "")
                kept = _LEFT.get((platform, record["id"]))
                try:
                    if platform == "instagram" and kept and now - kept[0] < LEFT_TTL:
                        row["uploadsLeft"] = kept[1]
                    else:
                        row["uploadsLeft"] = connect(platform, name, vault, ledger, **options).uploads_left()
                        _LEFT[platform, record["id"]] = (now, row["uploadsLeft"])
                except (DirectError, http.NoAnswer) as exc:
                    row["missing"] = f"No answer about today's uploads: {exc}"
    return rows


def command(platform: str) -> str:
    return f"python scripts/direct_upload.py signin {platform}"


def setup_items(state: Path) -> list[dict]:
    items = []
    for index, row in enumerate(accounts(state)):
        name = NAMES[row["platform"]]
        who = row["account"] or "No account"
        left = "" if row["uploadsLeft"] is None else f" {row['uploadsLeft']} uploads left today."
        if row["connected"]:
            route = "Uploads from this PC." if row["direct"] else "Signed in, but posts still go through the iPhone."
            detail = f"{who}: {route}{left}{' ' + row['missing'] + '.' if row['missing'] else ''}"
            if row.get("signInEnds"):
                detail += f" The sign-in ends on {row['signInEnds'][:10]}."
            items.append(item(f"direct{index}", "ok", f"{name} from this PC", detail, required=False, step="apps"))
        else:
            items.append(item(f"direct{index}", "action", f"{name} from this PC", f"{who}: not connected. Missing: {row['missing']}.",
                              "Sign in once in your browser. docs/direct-uploads.md has every step.", required=False, step="apps",
                              commands=[command(row["platform"])],
                              gives="Uploads the finished file straight from this PC, without the iPhone."))
    return items
