"""Which accounts upload from this PC through the platform's official API, and how far each post is.

Kept free of network code: ``core.Store`` reads it to build every release, and the upload
worker (``video_drop/direct``) writes the rows. An account goes direct once it is signed in
(``scripts/direct_upload.py signin``); every other account stays on the iPhone.
"""

from __future__ import annotations

import json
import sqlite3

from .accounts import same_account

# Instagram's API publishes at once and has no scheduler, so a scheduled reel stays on the phone.
MODES = {"youtube": ("post_now", "schedule"), "instagram": ("post_now",)}
WAITING_NOTE = "Uploads from this PC when you press the button."
CROSSPOST_NOTE = ("Instagram uploads from this PC on this account, and that route cannot share to Facebook or "
                  "Threads. Post it yourself and confirm it here, or put the account back on the phone.")

# Stages of a post whose final request this app may have sent; before them nothing is public.
CLAIMED = ("claimed", "last", "live")

SCHEMA = """
    CREATE TABLE IF NOT EXISTS direct_post (
        release_id INTEGER NOT NULL REFERENCES release(id), platform TEXT NOT NULL,
        state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', revision TEXT NOT NULL,
        queued_at TEXT NOT NULL, not_before TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
        stage TEXT NOT NULL DEFAULT '', remote TEXT NOT NULL DEFAULT '', remote_id TEXT NOT NULL DEFAULT '',
        sent_at TEXT NOT NULL DEFAULT '', PRIMARY KEY(release_id, platform)
    );
    CREATE TABLE IF NOT EXISTS direct_usage (bucket TEXT NOT NULL, at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS direct_block (bucket TEXT PRIMARY KEY, until TEXT NOT NULL);
"""


def accounts(db: sqlite3.Connection) -> dict[str, list[str]]:
    row = db.execute("SELECT value FROM setting WHERE key='direct_accounts'").fetchone()
    return json.loads(row[0]) if row else {}


def set_route(db: sqlite3.Connection, platform: str, account: str, direct: bool) -> None:
    saved = accounts(db)
    names = [name for name in saved.get(platform, []) if not same_account(name, account)]
    saved[platform] = [*names, account] if direct else names
    with db:
        db.execute("INSERT INTO setting(key,value) VALUES('direct_accounts',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (json.dumps(saved),))


def goes_direct(db: sqlite3.Connection, platform: str, account: str, mode: str) -> bool:
    return (mode in MODES.get(platform, ()) and bool(account)
            and any(same_account(name, account) for name in accounts(db).get(platform, [])))


def platforms(db: sqlite3.Connection, release: dict) -> list[str]:
    return [d["platform"] for d in release["destinations"]
            if goes_direct(db, d["platform"], d["account"], release["delivery_mode"])]


def posts(db: sqlite3.Connection, release_id: int) -> dict[str, dict]:
    """What the release page shows for each destination handed to the PC upload."""
    rows = db.execute("SELECT platform,state,note,stage FROM direct_post WHERE release_id=?", (release_id,))
    return {row[0]: {"state": "needs_you" if row[1] == "stopped" else "queued" if row[1] == "check" else row[1],
                     "note": row[2], "sent": row[3] in CLAIMED} for row in rows}
