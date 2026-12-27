"""Sign-ins for direct uploads: one file outside the app folder, encrypted for this Windows user.

``%LOCALAPPDATA%\\AutoiPhoneUploader\\direct-accounts.dpapi`` holds the owner's own Google and
Meta app keys and the tokens each account granted. Windows DPAPI ties it to the signed-in user
on this PC. Nothing here prints or logs a value.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .. import secret_store
from ..accounts import same_account


class VaultError(ValueError):
    pass


def default_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AutoiPhoneUploader" / "direct-accounts.dpapi"


def seal(value: object) -> str:
    return secret_store.protect(json.dumps(value))


def unseal(token: str) -> dict:
    return json.loads(secret_store.unprotect(token)) if token else {}


class Vault:
    def __init__(self, path: Path | None = None):
        self.path = path or default_path()

    def _load(self) -> dict:
        if not self.path.is_file():
            return {"clients": {}, "accounts": {}}
        try:
            return unseal(self.path.read_text(encoding="ascii"))
        except (OSError, ValueError, secret_store.SecretStoreError):
            raise VaultError("The saved sign-ins cannot be read by this Windows user; sign in again") from None

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(f".{os.getpid()}.part")
        part.write_text(seal(data), encoding="ascii")
        os.replace(part, self.path)

    def client(self, kind: str, client_id: str = "") -> dict | None:
        """The owner's developer app: the named one, else the one used last."""
        found = [c for c in self._load()["clients"].values() if c["kind"] == kind]
        if client_id:
            return next((c for c in found if c["client_id"] == client_id), None)
        return found[-1] if found else None

    def account(self, platform: str, name: str) -> dict | None:
        saved = self._load()["accounts"].get(platform, {})
        return next((record for key, record in saved.items() if same_account(key, name)), None)

    def connect(self, platform: str, name: str, record: dict, client: dict) -> None:
        data = self._load()
        data["clients"].pop(client["client_id"], None)
        data["clients"][client["client_id"]] = client
        saved = data["accounts"].setdefault(platform, {})
        for key in [key for key in saved if same_account(key, name)]:
            del saved[key]
        saved[name] = {**record, "client_id": client["client_id"], "problem": ""}
        self._save(data)

    def mark(self, platform: str, name: str, problem: str) -> None:
        data = self._load()
        for key, record in data["accounts"].get(platform, {}).items():
            if same_account(key, name):
                record["problem"] = problem
        self._save(data)

    def forget(self, platform: str, name: str) -> bool:
        data = self._load()
        saved = data["accounts"].get(platform, {})
        found = [key for key in saved if same_account(key, name)]
        for key in found:
            del saved[key]
        if found:
            self._save(data)
        return bool(found)
