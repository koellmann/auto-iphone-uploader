"""YouTube uploads through the YouTube Data API v3.

A video goes online (or into YouTube's own schedule) when its last byte arrives, so the post is
claimed before the first byte. The upload session is saved: after a crash the same session says
whether the video arrived or continues at the exact byte, which can never make a second video.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..accounts import same_account
from . import media
from .http import Http, NoAnswer, error_text
from .provider import (Later, LimitReached, NotConnected, Post, Provider, Receipt, Refused, Stopped, same_text)

DAILY_UPLOADS = 100
QUOTA_ZONE = ZoneInfo("America/Los_Angeles")
MAX_BYTES = 256 * 1024 ** 3
CHUNK = 32 * 1024 * 1024
MIN_LEAD = timedelta(minutes=15)
PROCESSING_WAIT = 180
CLOCK_SLACK = timedelta(minutes=5)


@dataclass(frozen=True)
class Endpoints:
    token: str = "https://oauth2.googleapis.com/token"
    api: str = "https://www.googleapis.com/youtube/v3"
    upload: str = "https://www.googleapis.com/upload/youtube/v3"


def quota_day(now: datetime) -> datetime:
    """The last midnight Pacific Time, when YouTube starts a new day of uploads."""
    local = now.astimezone(QUOTA_ZONE)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def next_quota_day(now: datetime) -> datetime:
    local = now.astimezone(QUOTA_ZONE) + timedelta(days=1)
    return local.replace(hour=0, minute=5, second=0, microsecond=0).astimezone(timezone.utc)


def refresh(http: Http, endpoints: Endpoints, client: dict, token: str) -> dict:
    return http.send("POST", endpoints.token, data={
        "client_id": client["client_id"], "client_secret": client["client_secret"],
        "grant_type": "refresh_token", "refresh_token": token})


CHANNEL_QUERY = {"part": "snippet,contentDetails", "mine": "true"}


def signed_in_channel(data: dict) -> dict:
    """The one channel a sign-in uploads to, from a ``channels`` answer."""
    items = data.get("items") or []
    if len(items) != 1:
        raise Stopped("This Google sign-in has no YouTube channel")
    channel = items[0]
    return {"id": channel["id"], "title": channel["snippet"].get("title", ""),
            "handle": channel["snippet"].get("customUrl", ""),
            "uploads": channel.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")}


def names_channel(channel: dict, name: str) -> bool:
    return any(value and same_account(value, name) for value in (channel["title"], channel["handle"]))


class YouTube(Provider):
    platform = "youtube"
    verification = "youtube_api_read_back"

    def __init__(self, name: str, record: dict, client: dict, ledger, *, http: Http | None = None,
                 endpoints: Endpoints = Endpoints(), clock=lambda: datetime.now(timezone.utc), sleep=time.sleep,
                 expired=lambda problem: None):
        self.name, self.record, self.client, self.ledger = name, record, client, ledger
        self.http = http or Http(sleep)
        self.endpoints, self.clock, self.sleep, self.expired = endpoints, clock, sleep, expired
        self.access, self.access_ends = "", datetime.min.replace(tzinfo=timezone.utc)
        self.channel: dict = {}

    @staticmethod
    def check_text(post: Post) -> None:
        if not post.title.strip():
            raise Stopped("YouTube needs a title")
        if len(post.title) > 100:
            raise Stopped(f"The YouTube title has {len(post.title)} characters; the limit is 100")
        if len(post.text) > 5000:
            raise Stopped(f"The YouTube description has {len(post.text)} characters; the limit is 5,000")
        if any(sign in post.title + post.text for sign in "<>"):
            raise Stopped("YouTube takes no < or > in a title or description")
        tags = sum(len(tag) + (2 if " " in tag else 0) for tag in post.tags) + max(0, len(post.tags) - 1)
        if tags > 500:
            raise Stopped(f"The YouTube tags have {tags} characters; the limit is 500")
        if post.publish_at and post.visibility != "public":
            raise Stopped("YouTube publishes a scheduled video as public; approve Public first")

    @staticmethod
    def check_file(source: Path) -> None:
        if source.stat().st_size > MAX_BYTES:
            raise Stopped("The file is larger than YouTube's 256 GB")
        if media.probe(source).seconds <= 0:
            raise Stopped(f"{source.name} has no length")

    def token(self, *, new: bool = False) -> str:
        if self.record.get("problem"):
            raise NotConnected(self.record["problem"])
        if self.access and not new and self.clock() < self.access_ends:
            return self.access
        answer = refresh(self.http, self.endpoints, self.client, self.record["refresh_token"])
        if answer.status_code >= 500 or answer.status_code == 429:
            raise Later("Google's sign-in service is busy")
        if not answer.ok:
            self._sign_in_again()
        data = answer.json()
        self.access = data["access_token"]
        self.access_ends = self.clock() + timedelta(seconds=int(data.get("expires_in", 3600)) - 300)
        return self.access

    def _sign_in_again(self):
        problem = f"The YouTube sign-in for {self.name} ended; sign in again"
        self.record["problem"] = problem
        self.expired(problem)
        raise NotConnected(problem)

    def _headers(self, **extra) -> dict:
        return {"Authorization": f"Bearer {self.token()}", **extra}

    def _get(self, path: str, **params) -> dict:
        for attempt in range(2):
            answer = self.http.read(f"{self.endpoints.api}/{path}", params=params, headers=self._headers())
            if answer.status_code == 401 and attempt == 0:
                self.token(new=True)
                continue
            break
        if answer.ok:
            return answer.json()
        raise self._trouble(answer)

    def _trouble(self, answer) -> Exception:
        """One exception for a refused request: the day is used up, a pause, or the owner's turn."""
        try:
            errors = answer.json()["error"].get("errors") or [{}]
            reason = errors[0].get("reason", "")
        except (ValueError, KeyError, AttributeError, TypeError):
            reason = ""
        text = error_text(answer)
        now = self.clock()
        if reason in ("quotaExceeded", "dailyLimitExceeded"):
            until = next_quota_day(now)
            self.ledger.block(self._project(), until)
            return LimitReached("YouTube's uploads for today are used up; goes on after midnight Pacific Time", until)
        if reason == "uploadLimitExceeded":
            until = now + timedelta(hours=24)
            self.ledger.block(self._own(), until)
            return LimitReached("YouTube says this channel reached its own upload limit; goes on in 24 hours", until)
        if reason in ("rateLimitExceeded", "userRateLimitExceeded", "uploadRateLimitExceeded") or answer.status_code == 429:
            return Later("YouTube asked for a pause", now + timedelta(minutes=5))
        if answer.status_code >= 500:
            return Later("YouTube did not answer properly")
        return Stopped(f"YouTube refused: {text}")

    def _project(self) -> str:
        return f"youtube-project:{self.client['client_id']}"

    def _own(self) -> str:
        return f"youtube-channel:{self.record['id']}"

    def check_account(self) -> None:
        self.channel = signed_in_channel(self._get("channels", **CHANNEL_QUERY))
        if self.channel["id"] != self.record["id"] or not names_channel(self.channel, self.name):
            raise Stopped(f"The sign-in opens the channel {self.channel['title']!r}, not {self.name!r}; nothing was uploaded")

    def uploads_left(self) -> int:
        now = self.clock()
        if self.ledger.blocked(self._project(), now) or self.ledger.blocked(self._own(), now):
            return 0
        return max(0, DAILY_UPLOADS - self.ledger.used(self._project(), quota_day(now)))

    def limit_ends(self) -> datetime:
        now = self.clock()
        ends = [self.ledger.blocked(bucket, now) for bucket in (self._project(), self._own())]
        return max((end for end in ends if end), default=next_quota_day(now))

    def prepare(self, post: Post, folder: Path) -> Path:
        self.check_file(post.source)
        return post.source

    def upload(self, post: Post, file: Path, step) -> None:
        if post.publish_at and post.publish_at < self.clock() + MIN_LEAD:
            raise Stopped(f"The posting time is less than {MIN_LEAD.seconds // 60} minutes away; pick a later one")
        size = file.stat().st_size
        status = {"privacyStatus": "private" if post.publish_at else post.visibility,
                  "selfDeclaredMadeForKids": False, "containsSyntheticMedia": False}
        if post.publish_at:
            status["publishAt"] = post.publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.ledger.use(self._project(), self.clock())
        answer = self.http.send(
            "POST", f"{self.endpoints.upload}/videos", params={"uploadType": "resumable", "part": "snippet,status"},
            headers=self._headers(**{"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/*"}),
            json={"snippet": {"title": post.title, "description": post.text, "tags": list(post.tags)}, "status": status})
        if not answer.ok:
            raise self._trouble(answer)
        session = answer.headers.get("Location", "")
        # The session address is all it takes to send, so it must be Google's own.
        if urlsplit(session)[:2] != urlsplit(self.endpoints.upload)[:2]:
            raise Stopped("YouTube answered with an unexpected upload address; nothing was uploaded")
        step.save(stage="opened", remote={"session": session, "size": size})
        step.claim()
        self._send(file, step, 0)

    def _send(self, file: Path, step, offset: int) -> None:
        size, troubles = step.remote["size"], 0
        with file.open("rb") as source:
            while True:
                source.seek(offset)
                chunk = source.read(CHUNK)
                if offset + len(chunk) == size and step.stage != "last":
                    step.save(stage="last")
                try:
                    answer = self.http.send("PUT", step.remote["session"], data=chunk, timeout=600, headers=self._headers(
                        **{"Content-Type": "video/*", "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{size}"}))
                except NoAnswer:
                    answer = None
                if answer is not None and answer.status_code < 500 and answer.status_code != 401:
                    found = self._arrived(answer, step)
                    if found is None:
                        return
                    troubles = 0 if found > offset else troubles + 1
                    offset = found
                    if not troubles:
                        continue
                else:
                    troubles += 1
                if troubles > 6:
                    raise Later("The connection to YouTube keeps dropping; the upload goes on where it stopped")
                self.sleep(min(2 ** troubles, 60))
                if answer is not None and answer.status_code == 401:
                    self.token(new=True)
                found = self._ask(step)
                if found is None:
                    return
                offset = found

    def _arrived(self, answer, step) -> int | None:
        """The next byte YouTube wants, or None once the video exists (``step.remote_id``)."""
        if answer.status_code == 308:
            received = answer.headers.get("Range", "")
            return int(received.rsplit("-", 1)[1]) + 1 if received else 0
        if answer.ok:
            step.save(stage="live", remote_id=answer.json()["id"])
            return None
        if answer.status_code in (404, 410):
            raise Refused("The upload session ended", sure=False,
                          then=Later("The upload session ended before the video was complete; starts again"))
        trouble = self._trouble(answer)
        raise Refused(str(trouble), then=trouble)

    def _ask(self, step) -> int | None:
        """How much of the video the saved session has; sends nothing."""
        for pause in (2, 5, None):
            try:
                answer = self.http.send("PUT", step.remote["session"], headers=self._headers(
                    **{"Content-Range": f"bytes */{step.remote['size']}", "Content-Length": "0"}))
                if answer.status_code == 401:
                    self.token(new=True)
                elif answer.status_code < 500:
                    return self._arrived(answer, step)
            except NoAnswer:
                pass
            if pause is None:
                raise Later("YouTube does not answer; the upload goes on where it stopped")
            self.sleep(pause)

    def publish(self, post: Post, step) -> None:
        """The upload itself published the video."""

    def recover(self, post: Post, step, *, refused: bool = False) -> bool:
        if step.remote_id:
            return True
        if not refused:
            try:
                offset = self._ask(step)
                if offset is None:
                    return True
                if post.publish_at and post.publish_at <= self.clock():
                    # Completed now, the video would go public at once instead of at its slot.
                    return False
                self._send(post.source, step, offset)
                return True
            except Refused as exc:
                refused = exc.sure
        if step.stage != "last":
            return False
        if found := self._look(post, step):
            step.save(stage="live", remote_id=found)
            return True
        if refused:
            return False
        raise Later("The last part of the upload got no answer and the video is not on the channel yet; looking again")

    def _look(self, post: Post, step) -> str | None:
        """The one video on the channel with this text and size, uploaded since the claim."""
        rows = self._get("playlistItems", part="snippet,contentDetails", playlistId=self.channel["uploads"], maxResults=50)
        since = step.sent_at - CLOCK_SLACK
        known = step.other_ids()
        ids = [row["contentDetails"]["videoId"] for row in rows.get("items", [])
               if datetime.fromisoformat(row["snippet"]["publishedAt"]) >= since
               and row["contentDetails"]["videoId"] not in known]
        if not ids:
            return None
        videos = self._get("videos", part="snippet,fileDetails", id=",".join(ids)).get("items", [])
        same = [v["id"] for v in videos if same_text(v["snippet"]["title"], post.title)
                and same_text(v["snippet"].get("description", ""), post.text)
                and int(v.get("fileDetails", {}).get("fileSize") or step.remote["size"]) == step.remote["size"]]
        if len(same) > 1:
            raise Stopped("The channel has more than one matching video; check it and confirm the right one here")
        return same[0] if same else None

    def receipt(self, post: Post, step) -> Receipt:
        waited = 0
        while True:
            items = self._get("videos", part="snippet,status,processingDetails", id=step.remote_id).get("items", [])
            if not items:
                raise Later("YouTube does not list the uploaded video yet")
            video = items[0]
            state = video["status"].get("uploadStatus")
            if state in ("failed", "rejected", "deleted"):
                why = video["status"].get("failureReason") or video["status"].get("rejectionReason") or state
                raise Stopped(f"YouTube received the video but did not accept it ({why}); check the channel")
            if state == "processed" or video.get("processingDetails", {}).get("processingStatus") == "succeeded":
                break
            if waited >= PROCESSING_WAIT:
                raise Later("Uploaded; YouTube is still processing it")
            self.sleep(15)
            waited += 15
        shape = media.probe(post.source)
        notes = []
        if shape.short:
            if "cover" not in step.remote:
                step.save(remote={**step.remote, "cover": self._cover(post, step.remote_id)})
            if step.remote["cover"]:
                notes.append(step.remote["cover"])
        privacy = video["status"].get("privacyStatus")
        choice = "posted"
        if post.publish_at and privacy == "private":
            planned = video["status"].get("publishAt")
            if not planned or datetime.fromisoformat(planned) != post.publish_at.replace(microsecond=0):
                raise Stopped("The video is on the channel, but YouTube shows another posting time; check it in YouTube Studio")
            choice = "scheduled"
        elif privacy != post.visibility:
            raise Stopped(f"The video is on the channel as {privacy}, not {post.visibility}; change it in YouTube Studio")
        link = f"https://www.youtube.com/{'shorts/' if shape.short else 'watch?v='}{step.remote_id}"
        return Receipt(step.remote_id, link, privacy, video["snippet"]["title"], video["snippet"].get("description", ""),
                       video["status"].get("publishAt") if choice == "scheduled" else video["snippet"].get("publishedAt", ""),
                       choice, tuple(notes))

    def _cover(self, post: Post, video_id: str) -> str:
        """The first frame as the picture, as the phone flow does. A refusal never fails the post."""
        try:
            answer = self.http.send("POST", f"{self.endpoints.upload}/thumbnails/set", params={"videoId": video_id},
                                    data=media.first_frame(post.source), headers=self._headers(**{"Content-Type": "image/jpeg"}))
            return "" if answer.ok else f"YouTube kept its own cover picture: {error_text(answer)}"
        except (Stopped, NoAnswer) as exc:
            return f"YouTube kept its own cover picture: {exc}"
