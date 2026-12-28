"""The iPhone belongs to its owner first: a run touches it only while its own app is in front.

Before every gesture the driver is asked for the state of the app the run expects. That question
goes to iOS about a process, not to the app about its screen, so a playing video cannot hang it.
Another app in front, or a locked screen, means the owner has the phone: the run stops there with
PhoneInUse, touches nothing and photographs nothing, and prepares again once the phone is locked
or has shown the same still picture for some minutes. That is a wait, not a failure.
"""

from __future__ import annotations

import time

from .phone import config, helpers
from .phone.wda_client import WDAError

SPRINGBOARD = "com.apple.springboard"
FOREGROUND = 4  # XCUIApplicationStateRunningForeground
IDLE_SECONDS = 180.0
WAIT_SECONDS = 1800.0
POLL_SECONDS = 15.0
CHECK_EVERY = 1.0  # a burst of gestures on one screen shares one answer
STILL = 0.02  # share of the picture that may change on a phone nobody touches


class PhoneInUse(RuntimeError):
    """The owner is using the iPhone; nothing more was touched."""

    def __init__(self, message: str = "The iPhone is in use; this waits until it is free. Nothing was posted"):
        super().__init__(message)


_expected: tuple[str, ...] = ()
_checked = 0.0
_driver_starts: int | None = None


def expect(*bundles: str) -> None:
    """The run itself put one of these apps in front. None given: the next screen is not known yet."""
    global _expected, _checked
    _expected, _checked = bundles, 0.0


def at_home() -> None:
    expect(SPRINGBOARD)


def _starts() -> int | None:
    """How often the link supervisor has started the phone driver; None when it does not say."""
    from . import link_supervisor

    return link_supervisor.read_status(link_supervisor.state_dir()).get("driverStarts")


def watch_driver(on: bool = True) -> None:
    """From here on, a driver restarted under the run ends this attempt (ensure)."""
    global _driver_starts
    _driver_starts = _starts() if on else None


def _same_driver() -> None:
    """A driver that starts puts itself in front, so the app is gone and nobody took the phone."""
    if _driver_starts is not None and _starts() not in (None, _driver_starts):
        from .repair import LinkLost
        raise LinkLost("The phone driver restarted, so the app is no longer in front; nothing was posted")


def _state(bundle: str) -> int | None:
    try:
        value = helpers.client()._session_request("POST", "/wda/apps/state", {"bundleId": bundle})
    except WDAError as exc:
        from .repair import cause
        if cause(exc) == "link":
            raise
        return None  # this driver cannot tell; the flow's own proof of each screen remains
    return value if isinstance(value, int) else None


def counts_as_front(bundle: str) -> bool:
    return _state(bundle) == FOREGROUND


def in_front() -> bool | None:
    """Is an app this run expects in front? None when that cannot be told."""
    if not _expected:
        return None
    if helpers.client().is_locked():
        return False
    if SPRINGBOARD in _expected:
        # The Home Screen, Control Center and the lock screen are all SpringBoard, which always
        # counts as running. The frontmost app is asked for only when no video app is in front.
        if any(_state(bundle) == FOREGROUND for bundle in config.AX_VIDEO_APPS):
            return any(_state(bundle) == FOREGROUND for bundle in _expected if bundle != SPRINGBOARD)
        return helpers.client().active_app().get("bundleId") in _expected
    states = [_state(bundle) for bundle in _expected]
    if FOREGROUND in states:
        return True
    return None if None in states else False


def ensure() -> None:
    """Raise PhoneInUse unless this run still has the phone. Two readings, so that one taken in the
    middle of the run's own switch between two apps does not count."""
    global _checked
    if time.monotonic() - _checked < CHECK_EVERY:
        return
    _same_driver()
    for last in (False, True):
        if in_front() is not False:
            _checked = time.monotonic()
            return
        if last:
            raise PhoneInUse()
        time.sleep(0.8)


def taken() -> bool:
    """Has the owner taken the phone? Errors count as no: the caller only leaves an app."""
    try:
        return in_front() is False
    except Exception:  # noqa: BLE001
        return False


class IdleWatch:
    """Tells from repeated looks whether nobody is using the phone. The pictures stay in memory."""

    def __init__(self) -> None:
        self.first: bytes | None = None
        self.since = self.last = 0.0

    def free(self) -> bool:
        from .phone.capture import pixels_png
        from .phone_link import changed_fraction

        if helpers.client().is_locked():
            self.first = None
            return True
        now, picture = time.monotonic(), pixels_png()
        if self.first is None or now - self.last > 6 * POLL_SECONDS or changed_fraction(self.first, picture) > STILL:
            self.first, self.since = picture, now
        self.last = now
        return now - self.since >= IDLE_SECONDS


def wait_until_free(timeout: float = WAIT_SECONDS) -> bool:
    """Look every few seconds, touching nothing, until the phone is locked or idle."""
    watch, deadline = IdleWatch(), time.monotonic() + timeout
    while True:
        try:
            if watch.free():
                expect()
                return True
        except (WDAError, OSError):
            pass  # no answer is not a free phone
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


class Guarded:
    """The phone driver with ``ensure()`` before each gesture, and a record of the app in front."""

    GESTURES = ("tap", "swipe", "long_press", "type_text", "set_clipboard", "set_portrait")

    def __init__(self, driver) -> None:
        self._driver = driver

    def __getattr__(self, name: str):
        value = getattr(self._driver, name)
        if name not in self.GESTURES:
            return value

        def gesture(*args, **kwargs):
            ensure()
            return value(*args, **kwargs)
        return gesture

    def press_home(self) -> None:
        ensure()
        at_home()
        self._driver.press_home()

    def open_app(self, name: str, wait_seconds: float = 0.0) -> None:
        ensure()
        expect(name if "." in name else self._driver._resolve_bundle(name))
        self._driver.open_app(name, wait_seconds=wait_seconds)

    def open_url(self, url: str) -> None:
        ensure()
        expect()  # the caller names the app the link opens with note_front_app()
        self._driver.open_url(url)

    def close_app(self, name: str) -> bool:
        ensure()
        if name in _expected:
            at_home()
        return self._driver.close_app(name)

    def note_front_app(self, bundle: str | None) -> None:
        """A share sheet is about to hand over to ``bundle``: until it has, the app before it is right too."""
        if bundle is not None:
            expect(bundle, *(b for b in _expected[:1] if b != bundle))
        self._driver.note_front_app(bundle)
