"""What every direct upload does, and the ways it can stop."""

from __future__ import annotations

import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


class DirectError(ValueError):
    """Stopped; the message is one line for the owner."""


class Stopped(DirectError):
    """Waits for the owner."""


class Later(DirectError):
    """Goes on by itself, at ``until`` or after a growing pause."""

    def __init__(self, message: str, until: datetime | None = None):
        super().__init__(message)
        self.until = until


class LimitReached(Later):
    """The platform takes no more uploads before ``until``."""


class NotConnected(Later):
    """The account needs a sign-in first."""


class Refused(DirectError):
    """The request that would have put the video online failed; look before anything else.

    ``sure``: the platform itself answered "no". ``then`` is what happens once the video is
    proven not to be there.
    """

    def __init__(self, message: str, then: DirectError | None = None, *, sure: bool = True):
        super().__init__(message)
        self.then = then or Stopped(message)
        self.sure = sure


@dataclass(frozen=True)
class Post:
    """One approved destination: exactly the text and file the owner confirmed."""
    release_id: int
    platform: str
    account: str
    title: str
    text: str
    tags: tuple[str, ...]
    visibility: str
    publish_at: datetime | None
    source: Path
    sha256: str
    revision: str


@dataclass(frozen=True)
class Receipt:
    id: str
    link: str
    visibility: str
    title: str
    text: str
    published_at: str
    choice: str = "posted"
    notes: tuple[str, ...] = field(default=())


def same_text(published: str, approved: str) -> bool:
    """Equal apart from what the platforms themselves trim: line-end spaces and blank ends."""
    def plain(value: str) -> str:
        lines = unicodedata.normalize("NFC", value).replace("\r\n", "\n").split("\n")
        return "\n".join(line.rstrip() for line in lines).strip()
    return plain(published) == plain(approved)


class Provider(ABC):
    """One signed-in account on one platform.

    ``step`` (runner.Step) is the saved record of this post. A provider saves every remote id
    there before it relies on it, and calls ``step.claim()`` before the first request that can
    put the video online, so a crash at any point leaves enough to look instead of post again.
    """

    platform: str
    verification: str

    @staticmethod
    @abstractmethod
    def check_text(post: Post) -> None:
        """Raise Stopped when the platform would not take this text."""

    @staticmethod
    @abstractmethod
    def check_file(source: Path) -> None:
        """Raise Stopped when the platform cannot take this video in any form."""

    @abstractmethod
    def check_account(self) -> None:
        """Raise Stopped unless the sign-in is the exact account the release names."""

    @abstractmethod
    def uploads_left(self) -> int:
        """Uploads still allowed in the current window."""

    @abstractmethod
    def limit_ends(self) -> datetime:
        """When to try again once ``uploads_left`` is 0."""

    @abstractmethod
    def prepare(self, post: Post, folder: Path) -> Path:
        """The file to send: the original, or a separate copy inside ``folder``."""

    @abstractmethod
    def upload(self, post: Post, file: Path, step) -> None:
        """Send the file. A platform that publishes on arrival claims the post in here."""

    @abstractmethod
    def publish(self, post: Post, step) -> None:
        """Wait until the upload is processed and put it online; sets ``step.remote_id``."""

    @abstractmethod
    def recover(self, post: Post, step, *, refused: bool = False) -> bool:
        """Look on the platform for a claimed post. True: found (``step.remote_id`` is set).
        False: proven not to be there. Later: cannot tell yet."""

    @abstractmethod
    def receipt(self, post: Post, step) -> Receipt:
        """Read the published post back from the account."""
