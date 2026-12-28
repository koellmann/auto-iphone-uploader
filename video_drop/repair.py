"""One way for every phone flow to start its preparation over.

Nothing is public before a flow records its final tap, so everything before it may be repeated:
a lost link is waited for, and an unknown screen, a wrong clip or a leftover composer is answered
by quitting the apps for real and preparing again from a known start. Each repeat also changes
something: the careful pace, more patience for slow screens, and another route to the screen that
failed (``Attempt.failed_at``). Once a final tap may have happened, nothing here runs again.

Link losses and screen failures have separate budgets: a weak USB port can drop the phone many
times in one long preparation without a single screen having gone wrong.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import failure_capture, phone_owner, taught_taps, turbo
from .phone.capture import CaptureError
from .phone.helpers import VideoSurfaceError
from .phone.wda_client import WDAError, WDATimeout

SCREEN_TRIES = 3
LINK_TRIES = 6
OWNER_TURNS = 6  # how often one run waits for the owner to finish with the phone


class PhoneUploadError(RuntimeError):
    def __init__(self, message: str = "", missing: dict | None = None):
        super().__init__(message)
        self.missing = missing  # {flow, stage, label, screen}: the control a step could not find


class NeedsOwner(PhoneUploadError):
    """Only the owner can clear this, so repeating the run would stop at the same place.

    ``look_again``: the cause was read from a screen, so it must be seen twice to be believed."""

    def __init__(self, message: str = "", missing: dict | None = None, *, look_again: bool = False):
        super().__init__(message, missing)
        self.look_again = look_again


class LinkLost(PhoneUploadError):
    """The phone link dropped and did not come back within the run's budget.

    ``needs``: the link supervisor's own words for what only a person can do (unlock, plug in ...)."""

    def __init__(self, message: str = "", *, needs: str = ""):
        super().__init__(message)
        self.needs = needs


# ---- what a stop means -------------------------------------------------------------

LINK_WORDS = ("cannot reach", "webdriveragent did not answer", "no screenshot", "screenshot failed", "phone link",
              "usbmux", "tunnel", "lockdown", "go-ios", "device not found", "no ios devices", "testmanagerd",
              "timed out", "timeout", "connection", "webdriveragent")
OWNER_WORDS = ("phone is locked. set phone_passcode", "stop is engaged", "typed the passcode but",
               "storage is full")
BUGS = (AttributeError, NameError, TypeError, LookupError, ImportError, AssertionError, StopIteration, ArithmeticError)


def _chain(exc: BaseException):
    seen = 0
    while exc is not None and seen < 6:
        yield exc
        exc, seen = exc.__cause__, seen + 1


def cause(exc: BaseException) -> str:
    """"owner", "in use", "link", "screen" or "bug": what stopped a flow, so what can put it right."""
    if isinstance(exc, BUGS):
        return "bug"
    for item in _chain(exc):
        text = str(item).casefold()
        if isinstance(item, phone_owner.PhoneInUse):
            return "in use"
        if isinstance(item, NeedsOwner) or any(word in text for word in OWNER_WORDS):
            return "owner"
        if isinstance(item, VideoSurfaceError):
            return "screen"
        if isinstance(item, (LinkLost, CaptureError, WDATimeout, subprocess.TimeoutExpired)):
            return "link"
        if isinstance(item, WDAError) and any(word in text for word in ("cannot reach", "did not answer", "wda session")):
            return "link"
        if not isinstance(item, (WDAError, PhoneUploadError, ValueError)) and any(word in text for word in LINK_WORDS):
            return "link"
    return "screen"


READ_OUT = re.compile(r"(?:[;,.]? ?(?:visible|the screen shows|the phone shows)\b:?|: ?\[).*$", re.IGNORECASE | re.DOTALL)
NOTHING_SENT = re.compile(r"[;.,]?\s*(?:and )?(?:nothing (?:was|more was) \w+|no upload was submitted|stop before "
                          r"[\w ]+|stop them and the run)\.?\s*$", re.IGNORECASE)


def plain(exc: BaseException) -> str:
    """The one cause of a stop in plain words, without screen dumps, driver paths or class names."""
    kind = cause(exc)
    text = " ".join(str(exc).split())
    if kind == "in use":
        return "the iPhone is in use"
    if kind == "link":
        needs = next((item.needs for item in _chain(exc) if isinstance(item, LinkLost) and item.needs), "")
        return needs.rstrip(".") or "the iPhone's connection to this PC dropped"
    if kind == "bug":
        return f"this app made a mistake of its own ({type(exc).__name__}: {text[:120]})"
    if isinstance(exc, VideoSurfaceError):
        return "a screen kept playing video, so it could not be read"
    if isinstance(exc, WDAError):
        if "RequestDenied" in text or "device was not" in text:
            return "the iPhone was locked"
        if "stale" in text.casefold() or "no such element" in text.casefold():
            return "a screen changed while it was being read"
        return "the iPhone refused a step: " + text.rsplit(": ", 1)[-1][:120]
    if label := re.match(r"Expected '([^']+)'; visible", text):
        return f"the screen did not show “{label[1]}”"
    text = READ_OUT.sub("", text)
    for _ in range(2):
        text = NOTHING_SENT.sub("", text)
    return text.strip(" .;:,")[:200] or "an unknown screen"


# ---- a leftover composer of ours, or the owner's own draft -----------------------------

COMPOSERS = "composers.json"
COMPOSER_HOURS = 24


def _composers() -> tuple[Path | None, dict]:
    state = failure_capture.CURRENT.get("state")
    if state is None:
        return None, {}
    path = Path(state) / COMPOSERS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return path, data if isinstance(data, dict) else {}


def _save_composers(path: Path, data: dict) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


def composer_opened(bundle: str, release_id: int) -> None:
    """This app is about to put the release's clip into ``bundle``: a composer left there is ours."""
    path, data = _composers()
    if path is not None:
        _save_composers(path, {**data, bundle: {"releaseId": release_id, "at": time.time()}})


def composer_closed(bundle: str) -> None:
    path, data = _composers()
    if path is not None and data.pop(bundle, None) is not None:
        _save_composers(path, data)


def composer_is_ours(bundle: str) -> bool:
    """May a composer found open in ``bundle`` be discarded? Only one this app opened itself."""
    path, data = _composers()
    if path is None:
        return True  # no run of ours is recorded here at all: a flow driven by hand or by a test
    opened = data.get(bundle) or {}
    return time.time() - float(opened.get("at", 0)) < COMPOSER_HOURS * 3600


# ---- starting over ---------------------------------------------------------------------


@dataclass(frozen=True)
class Attempt:
    number: int = 1
    failed_at: tuple[str, ...] = ()  # the stage each earlier screen failure stopped in

    def failed_in(self, *stages: str) -> bool:
        return any(stage in self.failed_at for stage in stages)


_patience = 1.0


def patience() -> float:
    """How much longer than usual a wait may take: a repeat gives slow screens more time."""
    return _patience


def quit_apps(bundles: tuple[str, ...]) -> None:
    """Home Screen, then quit each app for real, over USB and never through the driver, which a
    playing video may have frozen. An app whose upload may still be running is left alone."""
    from .phone import device
    from .phone_link import release_frozen_app, upload_pending

    try:
        release_frozen_app(device.ios_path())
        phone_owner.at_home()
    except Exception:  # noqa: BLE001 - the next step reads the phone and reports what is wrong
        return
    for bundle in bundles:
        if not upload_pending(bundle):
            try:
                device.kill_app(bundle)
            except Exception:  # noqa: BLE001 - one app that will not quit never keeps the others open
                pass


def close_floating_video() -> None:
    """With the Home Screen in front, quit a video app that still counts as in front: its video
    floats over every other app, covers their controls and hides who really is in front."""
    from .phone import config, device
    from .phone_link import upload_pending

    floating = [bundle for bundle in config.AX_VIDEO_APPS if phone_owner.counts_as_front(bundle)]
    if floating:
        time.sleep(2.0)  # an app that was only just left counts as in front for over a second
    for bundle in floating:
        if phone_owner.counts_as_front(bundle) and not upload_pending(bundle):
            device.kill_app(bundle)


def keep_evidence(exc: BaseException, *, picture: bool) -> None:
    failure_capture.snap(exc, again=True, picture=picture)


def prepare(work, *, app: str, start_over, recover, tapped=lambda: False, stage=lambda name: None,
            screen_tries: int = SCREEN_TRIES, link_tries: int = LINK_TRIES):
    """Run ``work(attempt)`` until it returns, starting over after each stop that a repeat can fix.

    ``start_over()`` brings the phone back to a known start, ``recover()`` waits for the link and
    says whether it is back, ``tapped()`` says whether a final tap is already recorded."""
    global _patience
    links = seen_owner = number = turns = 0
    failed_at: list[str] = []
    try:
        while True:
            number += 1
            _patience = 1.0 + 0.5 * min(len(failed_at), 2)
            try:
                phone_owner.watch_driver()
                if number > 1:
                    start_over()
                return work(Attempt(number, tuple(failed_at)))
            except Exception as exc:
                if tapped():
                    raise
                kind, where = cause(exc), taught_taps.STAGE
                if kind == "in use":
                    turns += 1
                    turbo.stumbled()
                    stage("waiting_for_a_free_phone")
                    if turns > OWNER_TURNS or not phone_owner.wait_until_free():
                        raise
                    continue
                keep_evidence(exc, picture=kind != "link")
                turbo.stumbled()
                if kind == "bug" or kind == "owner" and (seen_owner or not getattr(exc, "look_again", False)):
                    raise
                seen_owner += kind == "owner"
                if kind == "link":
                    links += 1
                    if links >= link_tries:
                        raise LinkLost(f"The phone link dropped {links} times while {app} was being prepared; "
                                       "nothing was posted") from exc
                else:
                    failed_at.append(where)
                    if len(failed_at) >= screen_tries:
                        raise
                print(json.dumps({"startOver": app, "try": number + 1, "because": plain(exc), "stage": where},
                                 ensure_ascii=False), file=sys.stderr, flush=True)
                stage("recover_phone_link" if kind == "link" else "start_over")
                back = recover()
                if not back:
                    raise LinkLost(f"The phone link did not come back while {app} was being prepared; "
                                   "nothing was posted",
                                   needs=back.message if getattr(back, "needs", "") else "") from exc
    finally:
        _patience = 1.0
        phone_owner.watch_driver(False)
