"""Instagram Reels through the Instagram API with Facebook Login.

Uploading only fills a container nobody can see; one later call publishes it. The post is
claimed right before that call. A container can be published once, and it says afterwards
whether it was, so a crash or a lost answer is settled by asking it.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from ..accounts import same_account
from . import media
from .http import Http, NoAnswer, error_text
from .provider import (Later, LimitReached, NotConnected, Post, Provider, Receipt, Refused, Stopped, same_text)

API_VERSION = "v27.0"
PROCESSING_WAIT = 600
CLOCK_SLACK = timedelta(minutes=5)
# A publish call without an answer may still be running.
SETTLE = timedelta(minutes=2)
SIGN_IN_CODES = {102, 190, 463, 467}
PAUSE_CODES = {4, 17, 32, 613}
DAY_FULL = 2207042
SPAM = 2207051
NOT_READY = {2207027, 2207008}


@dataclass(frozen=True)
class Endpoints:
    graph: str = f"https://graph.facebook.com/{API_VERSION}"
    upload: str = "https://rupload.facebook.com"


def graph_error(answer) -> dict:
    try:
        error = answer.json().get("error")
    except (ValueError, AttributeError):
        error = None
    return error if isinstance(error, dict) else {}


class Instagram(Provider):
    platform = "instagram"
    verification = "instagram_api_read_back"

    def __init__(self, name: str, record: dict, client: dict, ledger, *, http: Http | None = None,
                 endpoints: Endpoints = Endpoints(), clock=lambda: datetime.now(timezone.utc), sleep=time.sleep,
                 expired=lambda problem: None):
        self.name, self.record, self.client, self.ledger = name, record, client, ledger
        self.http = http or Http(sleep)
        self.endpoints, self.clock, self.sleep, self.expired = endpoints, clock, sleep, expired

    @staticmethod
    def check_text(post: Post) -> None:
        if not post.text.strip():
            raise Stopped("The Instagram caption is empty")
        if len(post.text) > 2200:
            raise Stopped(f"The Instagram caption has {len(post.text)} characters; the limit is 2,200")
        hashtags, mentions = (len(re.findall(rf"(?<!\w){sign}\w", post.text)) for sign in "#@")
        if hashtags > 30:
            raise Stopped(f"The Instagram caption has {hashtags} hashtags; the limit is 30")
        if mentions > 20:
            raise Stopped(f"The Instagram caption has {mentions} mentions; the limit is 20")

    @staticmethod
    def check_file(source: Path) -> None:
        if refusal := media.instagram_refusal(media.probe(source)):
            raise Stopped(refusal)

    def _headers(self) -> dict:
        if self.record.get("problem"):
            raise NotConnected(self.record["problem"])
        return {"Authorization": f"Bearer {self.record['token']}"}

    def _get(self, path: str, **params) -> dict:
        answer = self.http.read(f"{self.endpoints.graph}/{path}", params=params, headers=self._headers())
        if answer.ok:
            return answer.json()
        raise self._trouble(answer)

    def _trouble(self, answer) -> Exception:
        error = graph_error(answer)
        code, part = error.get("code"), error.get("error_subcode")
        now = self.clock()
        if answer.status_code == 401 or code in SIGN_IN_CODES:
            problem = f"The Instagram sign-in for {self.name} ended; sign in again"
            self.record["problem"] = problem
            self.expired(problem)
            return NotConnected(problem)
        if part == DAY_FULL:
            until = now + timedelta(hours=1)
            self.ledger.block(self._bucket(), until)
            return LimitReached("Instagram's posts for 24 hours are used up; goes on when it allows more", until)
        if part == SPAM:
            return Stopped("Instagram blocked this post as spam; look in the Instagram app before you try again")
        if part in NOT_READY:
            return Later("Instagram is not ready to publish the video yet", now + timedelta(minutes=2))
        if code in PAUSE_CODES:
            return Later("Instagram asked for a pause", now + timedelta(minutes=30))
        if answer.status_code >= 500 or error.get("is_transient"):
            return Later("Instagram did not answer properly")
        return Stopped(f"Instagram refused: {error_text(answer)}")

    def _bucket(self) -> str:
        return f"instagram:{self.record['id']}"

    def check_account(self) -> None:
        found = self._get(self.record["id"], fields="id,username")
        if str(found.get("id")) != self.record["id"] or not same_account(found.get("username", ""), self.name):
            raise Stopped(f"The sign-in opens the account {found.get('username', '')!r}, not {self.name!r}; nothing was uploaded")

    def uploads_left(self) -> int:
        if self.ledger.blocked(self._bucket(), self.clock()):
            return 0
        rows = self._get(f"{self.record['id']}/content_publishing_limit", fields="quota_usage,config").get("data") or [{}]
        # Instagram's pages name both 50 and 100 a day, so the account's own number decides.
        total = rows[0].get("config", {}).get("quota_total", 50)
        return max(0, int(total) - int(rows[0].get("quota_usage", 0)))

    def limit_ends(self) -> datetime:
        now = self.clock()
        return self.ledger.blocked(self._bucket(), now) or now + timedelta(hours=1)

    def prepare(self, post: Post, folder: Path) -> Path:
        ready = folder / f"release{post.release_id}-{post.sha256[:12]}-instagram.mp4"
        return ready if ready.is_file() else media.instagram_file(post.source, ready)[0]

    def _container(self, step) -> dict:
        return self._get(step.remote["container"], fields="id,status,status_code,video_status")

    def upload(self, post: Post, file: Path, step) -> None:
        if step.stage == "uploaded":
            try:
                if self._container(step).get("status_code") in ("IN_PROGRESS", "FINISHED"):
                    return
            except Stopped:
                pass  # an old container is gone after a day; it was never published
        size = file.stat().st_size
        answer = self.http.send("POST", f"{self.endpoints.graph}/{self.record['id']}/media", headers=self._headers(), data={
            "media_type": "REELS", "upload_type": "resumable", "caption": post.text,
            "share_to_feed": "true", "thumb_offset": "0"})
        if not answer.ok:
            raise self._trouble(answer)
        made = answer.json()
        address = made.get("uri", "")
        if urlsplit(address)[:2] != urlsplit(self.endpoints.upload)[:2]:
            raise Stopped("Instagram answered with an unexpected upload address; nothing was uploaded")
        step.save(stage="opened", remote={"container": str(made["id"])})
        self._send(file, address, size, step)
        step.save(stage="uploaded")

    def _send(self, file: Path, address: str, size: int, step) -> None:
        offset = 0
        for attempt in range(6):
            try:
                with file.open("rb") as body:
                    body.seek(offset)
                    answer = self.http.send("POST", address, data=body, timeout=900, headers={
                        "Authorization": f"OAuth {self.record['token']}", "offset": str(offset), "file_size": str(size)})
                if answer.ok and answer.json().get("success", True):
                    return
                if answer.status_code < 500 and not answer.json().get("debug_info", {}).get("retriable"):
                    detail = answer.json().get("debug_info", {}).get("message")
                    raise Stopped(f"Instagram did not take the file: {detail}") if detail else self._trouble(answer)
            except NoAnswer:
                pass
            self.sleep(min(2 ** (attempt + 1), 60))
            sent = self._container(step).get("video_status", {}).get("uploading_phase", {})
            if sent.get("status") == "complete":
                return
            offset = int(sent.get("bytes_transferred") or 0)
        raise Later("The connection to Instagram keeps dropping; the upload starts again")

    def publish(self, post: Post, step) -> None:
        waited = 0
        while (state := self._container(step)).get("status_code") != "FINISHED":
            if state.get("status_code") == "ERROR":
                step.reset()
                raise Stopped(f"Instagram could not process the video: {state.get('status', '')}"[:240])
            if state.get("status_code") == "EXPIRED":
                step.reset()
                raise Later("The upload waited more than a day at Instagram; starts again")
            if waited >= PROCESSING_WAIT:
                raise Later("Uploaded; Instagram is still processing it, nothing is public yet")
            self.sleep(20)
            waited += 20
        step.claim()
        answer = self.http.send("POST", f"{self.endpoints.graph}/{self.record['id']}/media_publish",
                                headers=self._headers(), data={"creation_id": step.remote["container"]}, timeout=180)
        if answer.ok:
            step.save(stage="live", remote_id=str(answer.json()["id"]))
            return
        trouble = self._trouble(answer)
        raise Refused(str(trouble), then=trouble, sure=answer.status_code < 500)

    def recover(self, post: Post, step, *, refused: bool = False) -> bool:
        if step.remote_id:
            return True
        if found := self._look(post, step):
            step.save(stage="live", remote_id=found)
            return True
        state = self._container(step).get("status_code")
        if state in ("EXPIRED", "ERROR"):
            return False
        if state == "FINISHED" and (refused or self.clock() - step.sent_at >= SETTLE):
            step.stage_if_absent = "uploaded"
            return False
        raise Later("Instagram has not said yet whether the Reel went out; looking again", self.clock() + SETTLE)

    def _look(self, post: Post, step) -> str | None:
        since, known = step.sent_at - CLOCK_SLACK, step.other_ids()
        rows = self._get(f"{self.record['id']}/media", fields="id,caption,timestamp,media_product_type", limit=50)
        same = [str(row["id"]) for row in rows.get("data", [])
                if datetime.fromisoformat(row["timestamp"]) >= since and str(row["id"]) not in known
                and same_text(row.get("caption", ""), post.text)]
        if len(same) > 1:
            raise Stopped("The account has more than one matching Reel; check it and confirm the right one here")
        return same[0] if same else None

    def receipt(self, post: Post, step) -> Receipt:
        found = self._get(step.remote_id, fields="id,caption,permalink,timestamp,username")
        if not same_account(found.get("username", ""), self.name):
            raise Stopped(f"The Reel is on {found.get('username', '')!r}, not on {self.name!r}; check the account")
        if not found.get("permalink"):
            raise Later("Instagram has no link for the Reel yet")
        return Receipt(step.remote_id, found["permalink"], "public", "", found.get("caption", ""), found.get("timestamp", ""))
