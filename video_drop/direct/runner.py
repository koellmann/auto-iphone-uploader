"""The upload line: approved destinations go out one after another, each at most once.

``direct_post`` in the app's database is both the line and the record of intent. A crash or a
lost answer never leads straight to a second try: a claimed post is looked up on the platform
first and only starts again when the platform shows it is not there.
"""

from __future__ import annotations

import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import direct_route
from ..accounts import load_targets, require_target
from ..core import Store, digest
from . import http, media
from .instagram import Instagram
from .provider import (DirectError, Later, LimitReached, NotConnected, Post, Provider, Receipt, Refused, Stopped,
                       same_text)
from .vault import Vault, VaultError, seal, unseal
from .youtube import YouTube

PROVIDERS: dict[str, type[Provider]] = {"youtube": YouTube, "instagram": Instagram}
NAMES = {"youtube": "YouTube", "instagram": "Instagram"}
CLIENT_KINDS = {"youtube": "google", "instagram": "meta"}
MAX_ATTEMPTS = 8
# How long a claimed post is looked for before the owner is asked.
LOOK_FOR = timedelta(hours=24)
SIGN_IN_RECHECK = timedelta(minutes=5)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Ledger:
    """Uploads counted and limits met, per app project or account."""

    def __init__(self, db):
        self.db = db

    def use(self, bucket: str, at: datetime) -> None:
        with self.db:
            self.db.execute("INSERT INTO direct_usage(bucket,at) VALUES(?,?)", (bucket, at.isoformat()))

    def used(self, bucket: str, since: datetime) -> int:
        rows = self.db.execute("SELECT at FROM direct_usage WHERE bucket=?", (bucket,))
        return sum(datetime.fromisoformat(row[0]) >= since for row in rows)

    def block(self, bucket: str, until: datetime) -> None:
        with self.db:
            self.db.execute("INSERT INTO direct_block(bucket,until) VALUES(?,?) ON CONFLICT(bucket) DO UPDATE SET until=excluded.until",
                            (bucket, until.isoformat()))

    def blocked(self, bucket: str, now: datetime) -> datetime | None:
        row = self.db.execute("SELECT until FROM direct_block WHERE bucket=?", (bucket,)).fetchone()
        until = datetime.fromisoformat(row[0]) if row else None
        return until if until and until > now else None


class Step:
    """The saved record of one post. ``remote`` holds the platform's upload address, so it is sealed."""

    def __init__(self, store: Store, row, clock):
        self.store, self.clock = store, clock
        self.release_id, self.platform = row["release_id"], row["platform"]
        self.revision, self.attempts, self.stage = row["revision"], row["attempts"], row["stage"]
        self.remote, self.remote_id = unseal(row["remote"]), row["remote_id"]
        self.sent_at = datetime.fromisoformat(row["sent_at"]) if row["sent_at"] else None
        self.stage_if_absent = ""

    @property
    def claimed(self) -> bool:
        return self.stage in direct_route.CLAIMED

    def save(self, **changes) -> None:
        for key, value in changes.items():
            setattr(self, key, value)
        if "remote" in changes:
            changes["remote"] = seal(changes["remote"])
        if "sent_at" in changes:
            changes["sent_at"] = changes["sent_at"].isoformat() if changes["sent_at"] else ""
        with self.store.db:
            self.store.db.execute(f"UPDATE direct_post SET {','.join(f'{key}=?' for key in changes)} WHERE release_id=? AND platform=?",
                                  (*changes.values(), self.release_id, self.platform))

    def reset(self) -> None:
        self.save(stage="", remote={}, remote_id="", sent_at=None)

    def claim(self) -> None:
        """Take the destination for this app; the phone and every other run stop at it from here on."""
        self.store.mark_unconfirmed(self.release_id, self.platform, expected_revision=self.revision)
        self.save(stage="claimed", sent_at=self.clock())

    def give_back(self, why: str) -> None:
        """The platform shows the post is not there: the destination is open again."""
        db = self.store.db
        db.execute("BEGIN IMMEDIATE")
        try:
            now = self.clock().isoformat()
            db.execute("UPDATE destination SET status='pending',updated_at=? WHERE release_id=? AND platform=? AND status='unconfirmed'",
                       (now, self.release_id, self.platform))
            started = {row[0] for row in db.execute("SELECT status FROM destination WHERE release_id=? AND status!='pending'", (self.release_id,))}
            db.execute("""UPDATE release SET updated_at=?, status=CASE WHEN status='archived' THEN status WHEN ? THEN 'needs_check'
                WHEN ? THEN 'partial' WHEN scheduled_at IS NOT NULL THEN 'reserved' ELSE 'draft' END WHERE id=?""",
                       (now, "unconfirmed" in started, bool(started), self.release_id))
            db.execute("UPDATE direct_post SET stage=?,sent_at='',remote_id='' WHERE release_id=? AND platform=?",
                       (self.stage_if_absent, self.release_id, self.platform))
            self.store._event(self.release_id, self.platform, "direct_not_sent", {"reason": why})
            db.commit()
        except Exception:
            db.rollback()
            raise
        self.stage, self.sent_at, self.remote_id = self.stage_if_absent, None, ""

    def other_ids(self) -> set[str]:
        return {row[0] for row in self.store.db.execute(
            "SELECT remote_id FROM direct_post WHERE platform=? AND remote_id!='' AND release_id!=?", (self.platform, self.release_id))}


def database(state: Path) -> Store:
    return Store(Path(state) / "video-drop.sqlite", load_targets(Path(state)))


def destination(release: dict, platform: str) -> dict:
    return next(d for d in release["destinations"] if d["platform"] == platform)


def approved_post(store: Store, release: dict, platform: str) -> Post:
    """The confirmed text and file of one destination, by the same rules as a phone run."""
    row = destination(release, platform)
    name = NAMES[platform]
    if not row["revision_hash"]:
        raise Stopped(f"Confirm the {name} details first")
    if store._revision_hash(platform, row["account"], row["title"], row["description"], row["tags"],
                            row["visibility"]) != row["revision_hash"]:
        raise Stopped(f"The {name} details changed after you confirmed them; confirm them again")
    return Post(release_id=release["id"], platform=platform, account=require_target(store.account_targets, platform, row["account"]),
                title=row["title"], text=row["description"] or (row["title"] if platform == "instagram" else ""),
                tags=tuple(tag.strip().lstrip("#") for tag in row["tags"].split(",") if tag.strip()),
                visibility=row["visibility"],
                publish_at=(datetime.fromisoformat(release["scheduled_at"])
                            if release["delivery_mode"] == "schedule" and release["scheduled_at"] else None),
                source=Path(release["source_path"]), sha256=release["sha256"], revision=row["revision_hash"])


def check_source(post: Post) -> None:
    if not post.source.is_file() or digest(post.source) != post.sha256:
        raise Stopped("The source video changed or is missing")


def connect(platform: str, account: str, vault: Vault, ledger: Ledger, **options) -> Provider:
    record = vault.account(platform, account)
    client = vault.client(CLIENT_KINDS[platform], record["client_id"]) if record else None
    if not record or not client:
        raise NotConnected(f"{NAMES[platform]} is not signed in for {account}")
    return PROVIDERS[platform](account, record, client, ledger,
                               expired=lambda problem: vault.mark(platform, account, problem), **options)


def enqueue(store: Store, release: dict, platforms: list[str], clock=utc_now) -> list[str]:
    """Put approved destinations in the line. One already in the line, or already sent, is left alone."""
    added = [platform for platform in platforms if destination(release, platform)["status"] == "pending"
             and destination(release, platform)["revision_hash"]]
    for platform in added:
        PROVIDERS[platform].check_text(approved_post(store, release, platform))
    for platform in added:
        row, now = destination(release, platform), clock().isoformat()
        with store.db:
            store.db.execute("""INSERT INTO direct_post(release_id,platform,state,note,revision,queued_at) VALUES(?,?,'queued',?,?,?)
                ON CONFLICT(release_id,platform) DO UPDATE SET state='queued',note=excluded.note,revision=excluded.revision,
                queued_at=excluded.queued_at,not_before='',attempts=0,stage=CASE WHEN revision=excluded.revision THEN stage ELSE '' END
                WHERE state NOT IN ('queued','running','check')""",
                             (release["id"], platform, "Waits for its turn to upload from this PC.", row["revision_hash"], now))
    return added


@contextmanager
def only_one(state: Path):
    """Yield True in the one process that may upload; Windows frees the lock when that process ends."""
    import msvcrt
    Path(state).mkdir(parents=True, exist_ok=True)
    with (Path(state) / "direct.lock").open("a+b") as file:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def save_receipt(state: Path, store: Store, post: Post, provider: Provider, found: Receipt, sent: str) -> None:
    """Store the read-back post where the phone's receipts are, and settle the destination with it."""
    folder = Path(state) / "receipts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"release{post.release_id}-{post.platform}-direct.json"
    path.write_text(json.dumps({
        "releaseId": post.release_id, "platform": post.platform, "account": post.account, "choice": found.choice,
        "verification": provider.verification, "remoteId": found.id, "link": found.link, "visibility": found.visibility,
        "title": found.title, "text": found.text, "publishedAt": found.published_at, "textMatches": True,
        "revisionHash": post.revision, "sourceSha256": post.sha256, "sentFile": sent, "notes": list(found.notes),
        "readAt": utc_now().isoformat()}, ensure_ascii=False, indent=1), encoding="utf-8")
    store.record_receipt(post.release_id, post.platform, path.resolve().as_uri())


def advance(state: Path, store: Store, step: Step, make_provider) -> str:
    """Take one post as far as it goes now. Returns the line for the owner; raises DirectError otherwise."""
    release = store.release(step.release_id)
    status = destination(release, step.platform)["status"]
    name = NAMES[step.platform]
    if status in ("posted", "scheduled"):
        return f"{name} already has its receipt."
    if status == "unconfirmed" and not step.claimed:
        raise Stopped(f"An earlier try already reached {name}; check the account and confirm it here")
    if release["status"] in ("discarded", "archived") and status == "pending":
        raise Stopped("This video was removed from the queue")
    post = approved_post(store, release, step.platform)
    if post.revision != step.revision:
        raise Stopped("The text changed after the button was pressed; press it again to post the new text")
    if status == "pending" and step.platform not in release["directPlatforms"]:
        raise Stopped("This account posts from the iPhone now; press the button to post it there")
    provider = make_provider(post)
    provider.check_account()
    sent = post.source.name
    try:
        if status == "unconfirmed":
            found = provider.recover(post, step)
            if not found:
                step.give_back("not on the platform")
                raise Later("The last try did not reach the platform; starts again", step.clock())
        else:
            if not provider.uploads_left():
                raise LimitReached(f"No {name} uploads left today; goes on by itself", provider.limit_ends())
            check_source(post)
            file = provider.prepare(post, Path(state) / "direct")
            sent = file.name
            provider.upload(post, file, step)
            provider.publish(post, step)
    except Refused as exc:
        if not provider.recover(post, step, refused=exc.sure):
            step.give_back(str(exc))
            raise exc.then from None
    found = provider.receipt(post, step)
    if not same_text(found.text, post.text) or post.platform == "youtube" and not same_text(found.title, post.title):
        raise Stopped(f"The post is on {name} ({found.link}), but its text is not the text you confirmed; check it")
    save_receipt(state, store, post, provider, found, sent)
    for copy in (Path(state) / "direct").glob(f"release{post.release_id}-*-{post.platform}.mp4"):
        copy.unlink(missing_ok=True)
    return " ".join([f"{'Scheduled' if found.choice == 'scheduled' else 'Posted'}: {found.link}", *found.notes])


def settle(step: Step, exc: Exception) -> tuple[str, str]:
    """Save why a post stopped and when it goes on. Returns (state, note)."""
    now = step.clock()
    until = getattr(exc, "until", None)
    if isinstance(exc, VaultError):
        exc = NotConnected(str(exc))
    unexpected = not isinstance(exc, (DirectError, ValueError, http.NoAnswer))
    note = http.scrub(str(exc).strip() or type(exc).__name__)[:300]
    if unexpected:
        note = f"{type(exc).__name__}: {note}"
    if step.claimed and isinstance(exc, http.NoAnswer):
        note += ". Looks on the account before anything is sent again"
    attempts = step.attempts
    if isinstance(exc, NotConnected):
        until = now + SIGN_IN_RECHECK
    elif isinstance(exc, (Later, http.NoAnswer)) or step.claimed and not isinstance(exc, DirectError):
        if not isinstance(exc, LimitReached):
            attempts += 1
        over = now - step.sent_at > LOOK_FOR if step.claimed else attempts > MAX_ATTEMPTS
        if over:
            until, exc = None, Stopped(note)
            note += (". Check the account, then confirm it here" if step.claimed else ". Press the button to try again")
        else:
            until = until or now + timedelta(minutes=min(2 ** attempts, 60))
    else:
        until, exc = None, Stopped(note)
    state = "stopped" if isinstance(exc, Stopped) else "check" if step.claimed else "queued"
    step.save(state=state, note=note, attempts=attempts, not_before=until.isoformat() if until else "")
    return state, note


def drain(state: Path, *, vault: Vault | None = None, clock=utc_now, say=lambda line: None,
          stop: threading.Event | None = None, options: dict[str, dict] | None = None) -> list[dict]:
    """Work through everything due now. Returns one row per post; empty while another process uploads."""
    vault = vault or Vault()
    results, seen = [], set()
    with only_one(state) as mine:
        if not mine:
            say("Another window of this app is uploading; it takes the line from here.")
            return results
        with database(state) as store:
            ledger = Ledger(store.db)
            while not (stop and stop.is_set()):
                rows = store.db.execute("SELECT * FROM direct_post WHERE state IN ('queued','running','check') ORDER BY queued_at, rowid").fetchall()
                now = clock()
                row = next((r for r in rows if (r["release_id"], r["platform"], r["attempts"]) not in seen
                            and (not r["not_before"] or datetime.fromisoformat(r["not_before"]) <= now)), None)
                if row is None:
                    break
                seen.add((row["release_id"], row["platform"], row["attempts"]))
                step = Step(store, row, clock)
                say(f"Video {step.release_id}, {NAMES[step.platform]}: started")
                step.save(state="running", note="Uploading from this PC.")
                try:
                    note = advance(state, store, step, lambda post: connect(post.platform, post.account, vault, ledger, clock=clock,
                                                                               **(options or {}).get(post.platform, {})))
                    step.save(state="done", note=note, not_before="", remote={})
                    outcome = "done"
                except Exception as exc:
                    outcome, note = settle(step, exc)
                say(f"Video {step.release_id}, {NAMES[step.platform]}: {note}")
                results.append({"releaseId": step.release_id, "platform": step.platform, "state": outcome, "note": note})
    return results


def loop(state: Path, stop: threading.Event, interval: float = 20) -> None:
    import sys
    while not stop.wait(interval):
        try:
            drain(state, stop=stop, say=lambda line: print(f"Direct upload. {line}", file=sys.stderr, flush=True))
        except Exception as exc:
            print(f"Direct upload line: {http.scrub(exc)}", file=sys.stderr, flush=True)
