"""Keep the phone awake for a run: Low Power Mode off and Auto-Lock at Never, both restored after.

If the phone auto-locks during Edits' 4K export, the export pauses
("Export paused") and Instagram and TikTok both stop. Low Power Mode holds Auto-Lock at
30 seconds and greys out its row, so Low Power Mode goes off first.

Recorded on iOS 26 (fixtures settings/battery-switches-*, power-mode-*, display-brightness-*,
auto-lock-options-*): Settings rows are Buttons named com.apple.settings.<page>; Battery ->
Cell POWER_MODE_SPECIFIER_IDENTIFIER -> Switch LOW_POWER_MODE_IDENTIFIER_SWITCH (value "1" =
on); Display & Brightness -> Cell AUTOLOCK -> one Cell per choice named by its seconds ("30",
"60", ... "-1" = Never), the chosen one with a "checkmark" Button on its row. Only these names
authorize a tap. A row this iPhone does not list by name is looked for once by its words on the
screen; one that is not there at all is skipped, and the post goes on without it.
"""

from __future__ import annotations

import time
import zlib
from contextlib import contextmanager

from . import failure_capture, ocr
from .phone_changes import AWAKE, Changes
from .phone_ui import PhoneLayout
from .screens.snapshot import Element

SETTINGS = "com.apple.Preferences"
BATTERY = "com.apple.settings.battery"
POWER_MODE = "POWER_MODE_SPECIFIER_IDENTIFIER"
LOW_POWER_SWITCH = "LOW_POWER_MODE_IDENTIFIER_SWITCH"
DISPLAY = "com.apple.settings.displayAndBrightness"
AUTO_LOCK = "AUTOLOCK"
NEVER = "-1"
CHECKMARK = "checkmark"
CHOICE_IDS = (CHECKMARK, "30", "60", "120", "180", "240", "300", NEVER)


# The rows' own words, for an iOS version that names them differently.
ROW_WORDS = {BATTERY: "battery", POWER_MODE: "power mode", DISPLAY: "display & brightness", AUTO_LOCK: "auto-lock"}


class AwakeError(RuntimeError):
    pass


def row_by_words(phone, name: str) -> Element | None:
    """A Settings row found by the words OCR reads on it, with the value beside it in its label."""
    words = ROW_WORDS.get(name)
    if words is None:
        return None
    layout = _layout(phone)
    try:
        rows = ocr.screen_rows(phone.screenshot(), layout.width)
    except Exception:  # noqa: BLE001 - no text to read: the row stays unfound
        return None
    found = [r for r in rows if r["text"].casefold() == words and 0.12 * layout.height < r["y"] < 0.9 * layout.height]
    if len(found) != 1:
        return None
    row = found[0]
    beside = " ".join(r["text"] for r in rows if r is not row and abs(r["y"] - row["y"]) < 12 and r["x"] > row["x"])
    return Element("Cell", f"{row['text']}, {beside}".strip(", "), name, "", 0.0, row["y"] - 22.0, layout.width, 44.0)


def _elements(phone, names: tuple[str, ...]) -> tuple[Element, ...]:
    """Named rows by accessibility id, about 1 s each. Never the whole page: on iOS 27.2 a
    whole-screen snapshot can drop the phone off USB."""
    out = []
    for item in phone.elements_by_ids(names):
        rect = item["rect"]
        out.append(Element(item["type"].removeprefix("XCUIElementType"), item["label"], item["name"],
                           item["value"], float(rect["x"]), float(rect["y"]),
                           float(rect["width"]), float(rect["height"])))
    return tuple(out)


def _page_signature(phone) -> int:
    """A cheap fingerprint of the screen from a screenshot, to tell whether a swipe moved the page."""
    return zlib.crc32(phone.screenshot())


def _layout(phone) -> PhoneLayout:
    return PhoneLayout.from_info(phone.screen_info())


def settings_root(phone) -> None:
    """Settings on its first page, started fresh.

    Settings reopens where it was left: on a sub-page, or with text in its search field, where
    none of its rows exist (2026-11-15: a search left open stopped a post with "no battery row").
    Quitting it first clears the search; the walk back below covers a restored sub-page.
    """
    phone.press_home()
    time.sleep(0.8)
    quit_app = getattr(phone, "close_app", None)
    if quit_app is not None:
        try:
            quit_app(SETTINGS)
            time.sleep(0.6)
        except Exception:  # not running, or the driver could not quit it: the walk back still runs
            pass
    phone.open_app(SETTINGS, wait_seconds=1)
    for _ in range(6):
        back = [e for e in _elements(phone, ("BackButton",)) if e.type == "Button" and e.name == "BackButton"]
        if not back:
            return
        phone.tap(back[0].x, back[0].y)
        time.sleep(1.2)
    raise AwakeError("Settings did not return to its first page")


def find_row(phone, name: str, types: tuple[str, ...]) -> Element:
    """The one on-screen row named `name`: scroll down (pages open at the top), and back up once
    the page stops moving. Scrolling up first costs 25 s on Battery (measured)."""
    layout = _layout(phone)
    x = layout.width / 2
    down, last, turns = True, None, 0
    top, bottom = 0.12 * layout.height, 0.9 * layout.height
    for _ in range(14):
        named = [e for e in _elements(phone, (name,)) if e.name == name and e.type in types]
        found = {(e.left, e.top): e for e in named if top < e.y < bottom}
        if len(found) == 1:
            return next(iter(found.values()))
        if len(found) > 1:
            raise AwakeError(f"Settings shows {name!r} more than once")
        if len(named) == 1:  # listed but off screen: its position says which way to scroll
            down = named[0].y >= bottom
            phone.swipe(x, layout.height * (0.75 if down else 0.30), x, layout.height * (0.30 if down else 0.75), 0.4)
            time.sleep(0.6)
            continue
        # Not listed by id: the row is below or above the page. Swipe, and a page that looks the
        # same after the swipe (and again after a pause, for a page still loading) is at its end.
        if (row := row_by_words(phone, name)) is not None:
            return row
        before = _page_signature(phone)
        if last is not None and before == last:
            time.sleep(1.0)
            before = _page_signature(phone)
            if before == last:
                if turns:
                    break
                down, turns = not down, 1
        last = before
        if down:
            phone.swipe(x, layout.height * 0.75, x, layout.height * 0.30, 0.4)
        else:
            phone.swipe(x, layout.height * 0.30, x, layout.height * 0.75, 0.4)
        time.sleep(0.6)
    raise AwakeError(f"Settings has no {name!r} row on this iPhone")


def _open(phone, name: str, types: tuple[str, ...] = ("Button", "Cell"), settle: float = 2.0) -> None:
    row = find_row(phone, name, types)
    phone.tap(row.x, row.y)
    time.sleep(settle)


def _low_power_switch(phone) -> Element:
    return find_row(phone, LOW_POWER_SWITCH, ("Switch",))


def _power_mode_page(phone) -> None:
    """Battery -> Power Mode. A tap on Battery can miss, so a page without the row starts over once."""
    for attempt in range(2):
        settings_root(phone)
        _open(phone, BATTERY, settle=3.0)
        try:
            _open(phone, POWER_MODE, ("Cell",))
            return
        except AwakeError:
            if attempt:
                raise


def set_low_power(phone, on: bool, *, changing=lambda: None) -> bool:
    """Set Low Power Mode, proven by a second read. True only if this changed it; ``changing`` is
    called just before the tap."""
    _power_mode_page(phone)
    switch = _low_power_switch(phone)
    if (switch.value == "1") == on:
        return False
    changing()
    phone.tap(switch.x, switch.y)
    time.sleep(1.5)
    if (_low_power_switch(phone).value == "1") != on:
        raise AwakeError("Low Power Mode did not turn " + ("on" if on else "off") + "; check the phone")
    return True


def checked_choice(elements) -> str:
    """The Auto-Lock choice (its seconds, "-1" = Never) whose row carries the checkmark."""
    marks = [e for e in elements if e.name == CHECKMARK]
    rows = [e for e in elements if e.type == "Cell" and e.name.lstrip("-").isdigit()]
    chosen = {row.name for row in rows for mark in marks if row.top <= mark.y <= row.top + row.height}
    if len(chosen) != 1:
        raise AwakeError("Auto-Lock does not show exactly one chosen time")
    return chosen.pop()


def _auto_lock_page(phone) -> None:
    settings_root(phone)
    _open(phone, DISPLAY)
    _open(phone, AUTO_LOCK, ("Cell",))


def set_auto_lock(phone, choice: str, *, changing=lambda before: None) -> str | None:
    """Choose an Auto-Lock time; returns the one it replaced, None if it already was `choice`.

    The Display page's row already names the current time ("Auto-Lock, Never"), so a phone
    already on `choice` is left after one read, without opening the list (~10 s saved)."""
    settings_root(phone)
    _open(phone, DISPLAY)
    row = find_row(phone, AUTO_LOCK, ("Cell",))
    if choice == NEVER and row.label.strip().endswith(", Never"):
        return None
    phone.tap(row.x, row.y)
    time.sleep(2.0)
    before = checked_choice(_elements(phone, CHOICE_IDS))
    if before == choice:
        return None
    row = find_row(phone, choice, ("Cell",))
    changing(before)
    phone.tap(row.x, row.y)
    time.sleep(1.2)
    if checked_choice(_elements(phone, CHOICE_IDS)) != choice:
        raise AwakeError("Auto-Lock did not change; check the phone")
    return before


def restore_awake(phone, changes: Changes) -> None:
    """Put Auto-Lock and Low Power Mode back as the owner had them; what fails stays recorded."""
    problem = None
    for key, put_back in (("autoLock", lambda was: set_auto_lock(phone, was)),
                          ("lowPower", lambda was: set_low_power(phone, True))):
        if key in changes.values:
            try:
                put_back(changes.values[key])
                changes.done(key)
            except Exception as exc:  # noqa: BLE001 - the other one is still put back
                problem = problem or exc
    phone.press_home()
    if problem is not None:
        raise problem


@contextmanager
def stay_awake(phone):
    """Low Power Mode off and Auto-Lock at Never for the run; each restored only if changed here.

    One that cannot be set never keeps the other from being set; only when neither can is that
    raised, and the caller goes on without them."""
    from .phone_focus import extra, mark
    changes = Changes(failure_capture.CURRENT.get("state"), AWAKE)
    mark("prepare_settings")
    try:
        first = extra("Low Power Mode", lambda: set_low_power(
            phone, False, changing=lambda: changes.note("lowPower", True)))
        second = extra("Auto-Lock", lambda: set_auto_lock(
            phone, NEVER, changing=lambda before: changes.note("autoLock", before)))
        if first is not None and second is not None:
            raise first
        phone.press_home()
        yield
    finally:
        mark("restore_settings")
        restore_awake(phone, changes)
