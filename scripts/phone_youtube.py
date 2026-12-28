"""Deterministic OneDrive -> YouTube Short upload through SideTap/WDA.

Scheduled releases go through scripts/phone_youtube_schedule.py, which reuses this
preparation. A confirmed Post now run may tap Upload Short once; its result
remains unconfirmed until a native receipt is checked. No model, browser
session, or paid API is used by this script. An unexpected screen fails closed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from video_drop import failure_capture, phone_lock, phone_owner, phone_space, repair, taught_taps, turbo, usb_copy  # noqa: E402
from video_drop.repair import NeedsOwner, PhoneUploadError  # noqa: E402
from video_drop.phone import capture as phone_capture  # noqa: E402
from video_drop.phone_ui import (PhoneLayout, filled_radio, first_frame_point, share_app_position, share_rail_labels, share_rail_y,
                                 share_sheet_offset,
                                  size_shown, youtube_identity, youtube_page_account)
from video_drop.screens.labels import Labels
from video_drop.screens.matcher import MatchError, find
from video_drop.screens.model import Locator
from video_drop.screens.snapshot import Element, Snapshot, elements_from_tree
from video_drop import ocr
from video_drop import youtube_nav
from video_drop.youtube_nav import TRIM_X_POINT, YOU_TAB_ID, YOU_TAB_POINT, home_feed, open_tabs
from video_drop.phone_focus import FocusError, close_control_center, optional_focus, run_guards, upright
from video_drop.core import Store
from video_drop.phone_manifest import verify_youtube_manifest, youtube_input
from video_drop.accounts import load_targets
from video_drop.phone import device as phone_device
from video_drop.phone import helpers as phone_helpers
from video_drop.phone.helpers import VideoSurfaceError
from video_drop.phone.wda_client import WDAError
from video_drop.phone_link import busy, clear_upload, note_upload, recover, release_frozen_app, upload_linger, upload_pending
from video_drop import setup_check, source_route
from video_drop.files_app import FilesApp, FilesError

phone = None  # the vendored driver once connect_sidetap() ran; tests inject their own
pixel_source = None  # go-ios screenshot once the driver is connected; tests leave it unset


def connect_sidetap() -> None:
    """Bind the app's own phone driver (video_drop/phone). The name is historical."""
    global phone, pixel_source
    phone = phone_owner.Guarded(phone_helpers)
    pixel_source = phone_capture.pixels_png  # go-ios, or WDA's AX-free /screenshot if go-ios's service wedges
    youtube_nav.PIXELS_ONLY = PIXEL_FIRST


_layout: PhoneLayout | None = None


def layout(*, refresh: bool = False) -> PhoneLayout:
    global _layout
    if _layout is None or refresh:
        upright(phone)
        _layout = PhoneLayout.from_info(phone.screen_info())
    return _layout


def recover_link() -> bool:
    """Release a frozen app and wait for WDA; the link supervisor is the last resort."""
    def release() -> None:
        release_frozen_app(phone_device.ios_path())
        phone_owner.at_home()
    return recover(release=release)


def wake(driver, app: str) -> None:
    """Unlock the phone before a run's first touch, waiting out a link that is down right now.

    The Home Screen comes first, over USB: unlock() looks at the screen through the driver, which a
    video left in front, even paused, has frozen."""
    phone_owner.expect()

    def work(attempt: repair.Attempt) -> None:
        repair.quit_apps(())
        driver.unlock()
        repair.close_floating_video()
    repair.prepare(work, app=app, start_over=lambda: None, recover=recover_link, stage=stage)


def prepare_run(work, *, app: str, bundles: tuple[str, ...], store: Store, release_id: int, platform: str):
    """Run a platform's preparation through the shared repair loop (video_drop/repair.py).

    A repeat starts with Control Center closed, ``bundles`` and Files quit for real, and the
    phone unlocked. It never happens once the platform's final tap is recorded in the store."""
    def tapped() -> bool:
        return next(d for d in store.release(release_id)["destinations"]
                    if d["platform"] == platform)["status"] != "pending"

    def ready_to_tap(attempt: repair.Attempt):
        result = work(attempt)
        if pixels_only():
            phone_owner.ensure()  # the last look before the caller records and makes the final tap
        return result

    # An upload note protects an app from being quit. One with no recent final tap behind it
    # would only keep an old composer open, so it is dropped.
    recent = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    for bundle in bundles:
        if upload_pending(bundle) and store.db.execute(
                "SELECT 1 FROM event WHERE kind='unconfirmed' AND created_at>? LIMIT 1", (recent,)).fetchone() is None:
            clear_upload(bundle)

    def start_over() -> None:
        repair.quit_apps((*bundles, FILES_BUNDLE))
        phone.note_front_app(None)
        phone.unlock()
        try:
            close_control_center(phone)
        except FocusError:
            pass

    return repair.prepare(ready_to_tap, app=app, start_over=start_over, recover=recover_link, tapped=tapped, stage=stage)


def screen_pixels() -> bytes:
    """A screenshot that never touches WebDriverAgent: safe while a video plays.

    Live runs read through go-ios (set by connect_sidetap); without SideTap
    connected (tests) the injected phone's screenshot stands in.
    """
    if pixel_source is not None:
        return pixel_source()
    return phone.screenshot()


# Live runs read screens as text from a screenshot, not from the accessibility tree: on
# iOS 27.2 a whole-screen snapshot drops the phone off USB (6 of 6 on 2026-11-15; a run's 9
# snapshots rose from 1.2 s to 3.3 s each, then the link died), while screenshots never did.
# Controls that need exact state are looked up one at a time by id. VIDEO_DROP_TREE_READS=1
# puts the tree back for a phone where it is safe.
PIXEL_FIRST = os.environ.get("VIDEO_DROP_TREE_READS", "") != "1"


def pixels_only() -> bool:
    """True in a live run (a pixel source is bound) unless tree reads were asked for."""
    return PIXEL_FIRST and pixel_source is not None


def screen() -> list[dict]:
    """The screen's rows: OCR of a screenshot in live runs; the accessibility tree otherwise.

    The driver refuses every accessibility request while a video app it knows is in front is
    visibly playing (VideoSurfaceError); such a screen is read from pixels only, never asked."""
    if pixels_only():
        return pixel_rows()
    try:
        return phone.compact(phone.ocr())
    except VideoSurfaceError:
        return pixel_rows()


def still_tree(timeout: float = 15.0, *, driver=None) -> dict:
    """The accessibility tree once the video app in front stops playing (a preview that ends,
    a composer's clip that pauses); VideoSurfaceError if it is still playing at ``timeout``."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return (driver or phone).ui_tree()
        except VideoSurfaceError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1.0)


def still_named(names: tuple[str, ...], timeout: float = 15.0, *, driver=None) -> tuple[Element, ...]:
    """The controls with these exact accessibility ids, once the app in front stops playing.

    Live runs look each one up by id, never the whole screen (see PIXEL_FIRST); elsewhere the
    tree is read as before."""
    driver = driver or phone
    if not pixels_only():
        return elements_from_tree(still_tree(timeout, driver=driver))
    deadline = time.monotonic() + timeout
    while not turbo.known_still() and driver.video_in_front():
        if time.monotonic() >= deadline:
            raise VideoSurfaceError("the app in front is still playing a video")
        time.sleep(1.0)
    return elements_from_tree({"children": driver.elements_by_ids(names)})


ARROW_LEAD = re.compile(r"^[<‹]\s+")
ARROW_TAIL = re.compile(r"\s+[v>›]$")


def normalised_row(row: dict) -> dict:
    """OCR reads a back chevron or a drop-down arrow as text ("< Add details", "Accounts v");
    strip them so an exact label matches, and keep what OCR read under "ocrText"."""
    text = row.get("text", "")
    clean = ARROW_TAIL.sub("", ARROW_LEAD.sub("", text, count=1), count=1)
    return {**row, "text": clean, "ocrText": text} if clean != text else row


def pixel_rows() -> list[dict]:
    """Windows OCR of a WDA-free screenshot, as "OcrText" rows in points."""
    try:
        return [normalised_row(row) for row in ocr.screen_rows(screen_pixels(), layout().width)]
    except ocr.OcrError as exc:
        raise PhoneUploadError(f"A playing video screen can only be read by OCR, and OCR failed: {exc}; "
                               "nothing was uploaded") from exc


def live_element(label: str, kind: str) -> Element:
    """One control with its full frame from the live tree; compact rows keep only centers."""
    snapshot = Snapshot(layout().width, layout().height, elements_from_tree(phone.ui_tree()))
    try:
        found = find(snapshot, Locator(label=label, type=kind), Labels("en", {})).element
    except MatchError as exc:
        raise PhoneUploadError(str(exc)) from exc
    if found is None or not layout().contains({"x": found.x, "y": found.y}):
        raise PhoneUploadError(f"{label!r} is outside the screen")
    return found


# The details preview (measured 2026-11-16 on the 440 x 956 reference phone): the clip thumbnail.
THUMBNAIL_POINT = (55.0, 191.0)


class Frame:
    """An element's frame in points, with the names first_frame_point reads."""

    def __init__(self, rect: dict):
        self.left, self.top = float(rect["x"]), float(rect["y"])
        self.width, self.height = float(rect["width"]), float(rect["height"])

    @property
    def x(self) -> float:
        return self.left + self.width / 2

    @property
    def y(self) -> float:
        return self.top + self.height / 2


def frame_by_id(identifier: str) -> Frame | None:
    """One control's frame by exact accessibility id (a bounded lookup, never a whole-screen read)."""
    for found in phone.elements_by_ids((identifier,)):
        rect = found.get("rect") or {}
        if all(key in rect for key in ("x", "y", "width", "height")):
            frame = Frame(rect)
            if layout().contains({"x": frame.x, "y": frame.y}):
                return frame
    return None


def tap_id(identifier: str) -> None:
    frame = frame_by_id(identifier)
    if frame is None:
        raise PhoneUploadError(f"Expected control {identifier!r} on screen")
    phone.tap(frame.x, frame.y)


def details_handle(rows: list[dict]) -> str:
    """The one channel handle shown on YouTube's details screen, read from pixels."""
    handles = {m.group(0).casefold() for row in rows for m in [HANDLE.search(row.get("text", ""))] if m}
    if len(handles) != 1:
        raise PhoneUploadError(f"YouTube's details screen shows no single channel handle: {sorted(handles)}")
    return handles.pop()


def title_shown(title: str, rows: list[dict]) -> bool:
    """OCR may split or misread a long title: its first 12 characters, any case, must show."""
    head = title.strip()[:12].casefold()
    return any(head in row.get("text", "").casefold() for row in rows)


TIMINGS = Path(__file__).resolve().parent.parent / ".state" / "run-timings.jsonl"


def stage(name: str) -> None:
    """Report a step and keep its start time, so one run shows where every second goes."""
    taught_taps.STAGE = name
    print(json.dumps({"stage": name}), file=sys.stderr, flush=True)
    try:
        with TIMINGS.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"at": time.time(), "stage": name}) + "\n")
    except OSError:
        pass


# Controls drawn as an icon: OCR has no word to read, so a live run asks for them by id.
ICON_IDS = {"Back": youtube_nav.DETAILS_BACK_ID}
# OCR can read the icon or radio circle before a row as one letter ("O No, it's not made for kids").
ROW_GLYPH = re.compile(r"^\S\s+")


def ocr_key(text: str) -> str:
    """Text as OCR can tell it apart: it reads "AI use" as "Al use"."""
    return text.casefold().replace("l", "i").replace("|", "i")


def matches(label: str, *, exact: bool = True) -> list[dict]:
    needle = ocr_key(label)

    def reads(text: str) -> bool:
        text = ocr_key(text)
        return needle in (text, ROW_GLYPH.sub("", text)) if exact else needle in text

    found = [row for row in screen() if layout().contains(row) and reads(row["text"])]
    if not found and pixels_only() and label in ICON_IDS:
        frame = frame_by_id(ICON_IDS[label])
        if frame is not None:
            found = [{"text": label, "x": frame.x, "y": frame.y}]
    return found


def named_control(label: str) -> list[dict]:
    """The control iOS names ``label``, for a word OCR does not see: a bounded lookup by name."""
    if not pixels_only():
        return []
    frame = frame_by_id(label)
    return [] if frame is None else [{"text": label, "x": frame.x, "y": frame.y}]


def wait(label: str, *, timeout: float = 20, exact: bool = True) -> dict:
    deadline = time.monotonic() + timeout * repair.patience()
    reads = 0
    while time.monotonic() < deadline:
        found = matches(label, exact=exact)
        reads += 1
        if not found and exact and reads % 3 == 0:
            found = named_control(label)
        if found:
            taught_taps.LAST_MISSING = None
            return found[0]
        time.sleep(0.5)
    visible = [row["text"] for row in screen() if row.get("text")]
    try:
        size = {"width": layout().width, "height": layout().height}
    except Exception:
        size = None
    missing = taught_taps.missing_control(failure_capture.CURRENT.get("flow") or "", taught_taps.STAGE, label, size)
    taught_taps.LAST_MISSING = missing
    raise PhoneUploadError(f"Expected {label!r}; visible: {visible[:24]}", missing)


def tap_taught_spot(missing: dict | None) -> bool:
    """Press the spot the owner showed for this missing control. Never for a final submit control."""
    state = failure_capture.CURRENT.get("state")
    if not missing or state is None or taught_taps.is_final(missing["label"]):
        return False
    spot = taught_taps.lookup(state, missing["flow"], missing["stage"], missing["label"])
    if spot is None:
        return False
    x, y = spot["x"] * layout().width, spot["y"] * layout().height
    print(json.dumps({"taughtTap": missing["label"], "stage": missing["stage"], "x": round(x, 1), "y": round(y, 1)}),
          file=sys.stderr, flush=True)
    phone.tap(x, y)
    return True


def tap(label: str, *, timeout: float = 20, exact: bool = True) -> None:
    try:
        row = wait(label, timeout=timeout, exact=exact)
    except PhoneUploadError as exc:
        if not tap_taught_spot(exc.missing):  # the caller's next check proves the screen changed
            raise
        return
    phone.tap(row["x"], row["y"])


def assert_visible(label: str, *, exact: bool = True) -> None:
    wait(label, timeout=8, exact=exact)


HANDLE = re.compile(r"@[A-Za-z0-9._-]+")


def dismiss_offer(rows: list[dict]) -> bool:
    """Close a promotion YouTube lays over a page ("Not now" beside "Explore"); True when one was up."""
    found = [row for row in rows if row.get("text") in youtube_nav.DISMISS_WORDS]
    if len(found) != 1:
        return False
    phone.tap(found[0]["x"], found[0]["y"])
    time.sleep(1.0)
    return True


def accounts_row(timeout: float = 8) -> dict:
    """The You page's "Accounts" control. Read from pixels it carries its arrow ("Accounts v")."""
    deadline = time.monotonic() + timeout
    while True:
        shown = screen()
        rows = [row for row in shown if row.get("text", "").split(" ")[0] == "Accounts"]
        offers = [row for row in shown if row.get("text") in youtube_nav.DISMISS_WORDS]
        if len(rows) == 1 and not offers:
            return rows[0]
        if offers and time.monotonic() < deadline and dismiss_offer(shown):
            continue
        if time.monotonic() >= deadline:
            shown = [row["text"] for row in screen() if row.get("text")][:14]
            raise PhoneUploadError(f"Expected YouTube's Accounts control on the You page; the screen shows {shown}")
        time.sleep(0.5)


def header_handle(rows: list[dict]) -> str | None:
    """The one channel handle in the You page's header, from rows read as text (pixels)."""
    top = [row for row in rows if row.get("y", layout().height) < 0.35 * layout().height]
    handles = {match.group(0).casefold() for row in top for match in [HANDLE.search(row.get("text", ""))] if match}
    return handles.pop() if len(handles) == 1 else None


def youtube_header_account(timeout: float = 10) -> str:
    """The You tab renders its channel handle after the header frame; wait for it."""
    deadline = time.monotonic() + timeout
    while True:
        rows = screen()
        labels = [row["text"] for row in rows if row.get("text")]
        if pixels_only():
            handle = header_handle(rows)
            if handle:
                return handle
            if time.monotonic() >= deadline:
                raise PhoneUploadError(f"YouTube's You page shows no single channel handle: {labels[:10]}")
            time.sleep(0.5)
            continue
        try:
            return youtube_page_account(labels)
        except ValueError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def tap_you_tab() -> None:
    """The one "You" on the tab bar: on a playing feed OCR also reads video titles.

    A tab bar of icons only has no "You" to read: on the Home feed (known by its chips) the
    profile tab is tapped at its measured place. Callers prove the You page by "Accounts"."""
    # The tab's own accessibility id is exact and needs no screen read: a by-name lookup answers
    # on a playing feed and with an icon-only tab bar (measured 2026-11-15).
    lookup = getattr(phone, "elements_by_ids", None)
    if lookup is not None:
        try:
            tabs = [item for item in lookup((YOU_TAB_ID,)) if item.get("name") == YOU_TAB_ID]
        except WDAError:
            tabs = []
        if len(tabs) == 1:
            rect = tabs[0]["rect"]
            phone.tap(float(rect["x"]) + float(rect["width"]) / 2, float(rect["y"]) + float(rect["height"]) / 2)
            return
    deadline = time.monotonic() + 8
    reads = 0
    while True:
        rows = screen()
        reads += 1
        found = [row for row in rows if row.get("text") == "You" and layout().relative_band(row, top=0.85)]
        if len(found) == 1:
            phone.tap(found[0]["x"], found[0]["y"])
            return
        if not found and reads >= 2 and home_feed([row["text"] for row in rows if row.get("text")]):
            phone.tap(*layout().bottom_right_point(*YOU_TAB_POINT))
            return
        if time.monotonic() >= deadline:
            shown = [row["text"] for row in rows if row.get("text")][:14]
            raise PhoneUploadError(f"Expected one YouTube You tab, found {len(found)}; the screen shows {shown}")
        time.sleep(0.5)


# YouTube's own link to its You page. Opening the app there skips the Home feed, whose previews
# play at once: with video in front the phone dropped off USB about 10 s after a cold launch
# (6 of 6 on 2026-11-16), while the You page opened by this link stayed up (45 s, 19 screenshots).
YOU_PAGE_URL = "youtube://www.youtube.com/feed/library"


def open_you_page() -> bool:
    """Open YouTube straight on its You page by deep link; False when this driver cannot."""
    open_url = getattr(phone, "open_url", None)
    if not pixels_only() or open_url is None:
        return False
    from video_drop.phone_link import upload_pending
    if not upload_pending(YOUTUBE_BUNDLE):
        phone.close_app(YOUTUBE_BUNDLE)  # a fresh start: no restored player or unfinished upload
        time.sleep(0.6)
    try:
        open_url(YOU_PAGE_URL)
    except WDAError:
        return False
    phone.note_front_app(YOUTUBE_BUNDLE)
    return True


def show_you_page(*, by_tabs: bool = False) -> dict:
    """The You page in front, proven by its Accounts control; returns that control's row."""
    if not by_tabs and open_you_page():
        try:
            return accounts_row(timeout=15)
        except PhoneUploadError:
            pass  # the link landed elsewhere: walk there through the tabs instead
    open_tabs(phone)
    tap_you_tab()
    return accounts_row()


def ensure_youtube_channel(expected: str, *, by_tabs: bool = False) -> None:
    """Select a known signed-in channel before sending the file to YouTube. ``by_tabs`` skips the
    deep link: the other way to the same page, for a repeat after the link landed elsewhere."""
    stage("youtube_account")
    accounts = show_you_page(by_tabs=by_tabs)
    repair.composer_closed(YOUTUBE_BUNDLE)  # YouTube shows its own pages: no composer of ours is open
    if youtube_header_account() == expected.casefold():
        return
    phone.tap(accounts["x"], accounts["y"])
    turbo.pause(1.0)
    # The sheet lists each channel's handle; OCR can add words after it ("@name · 443 subscribers").
    options = [row for row in screen() if row.get("text", "").split(" ")[0].casefold() == expected.casefold()]
    if len(options) != 1:
        raise NeedsOwner(f"YouTube account {expected} is missing or ambiguous in YouTube's account list; "
                         "sign that channel in on the phone", look_again=True)
    phone.tap(options[0]["x"], options[0]["y"])
    if pixels_only():
        time.sleep(3.0)  # the switch reloads YouTube onto its Home feed; go back to the You page
        show_you_page()
    else:
        # The switch lands on the Home feed: its "You" tab, or its chips when the tabs are icons.
        deadline = time.monotonic() + 30
        while True:
            labels = [row["text"] for row in screen() if row.get("text")]
            if "You" in labels or home_feed(labels):
                break
            if time.monotonic() >= deadline:
                raise PhoneUploadError("YouTube did not return to its Home feed after the account switch")
            time.sleep(0.5)
        tap_you_tab()
        accounts_row()
    if youtube_header_account() != expected.casefold():
        raise PhoneUploadError(f"YouTube did not switch to {expected}")


SHEET_HEADER_GRACE = 15.0


def assert_share_sheet(data: dict, *, timeout: float = 180) -> None:
    deadline = time.monotonic() + timeout
    sheet_seen = None
    while time.monotonic() < deadline:
        labels = {row["text"] for row in screen()}
        if "shareSheet.activity.contentView" in labels:
            # The Files app's share sheet names the file without its extension.
            named = data["filename"] in labels or Path(data["filename"]).stem in labels
            sized = size_shown(data["sizeBytes"], labels)
            if named and sized:
                return
            # iOS draws the sheet before its header has the size ("Video" first, then
            # "Video · 159.8 MB"): give the header a moment before judging it.
            sheet_seen = sheet_seen or time.monotonic()
            if time.monotonic() - sheet_seen >= SHEET_HEADER_GRACE:
                raise PhoneUploadError("iOS share sheet has the wrong filename" if not named
                                       else "iOS share sheet has the wrong file size")
            time.sleep(0.5)
            continue
        if "ShareHVC.AppsAndActions.ScrollView" in labels and "More" in labels:
            tap("More")
        time.sleep(0.5)
    raise PhoneUploadError("iOS share sheet did not appear")


def scroll_to(label: str, *, exact: bool = True) -> None:
    for _ in range(4):
        if matches(label, exact=exact):
            return
        phone.swipe(*layout().reference_point(220, 780), *layout().reference_point(220, 350), 0.55)
    assert_visible(label, exact=exact)


_SOURCE_DB: Path | None = None


def set_source_db(db: Path) -> None:
    """The database the running flow loaded its release from; the source check must read the same one."""
    global _SOURCE_DB
    _SOURCE_DB = Path(db)


def source_db() -> Path:
    if _SOURCE_DB is not None:
        return _SOURCE_DB
    return Path(os.environ.get("VIDEO_DROP_STATE", Path(__file__).resolve().parent.parent / ".state")) / "video-drop.sqlite"


def usb_files_path(data: dict, db: Path):
    """Copy the release's exact file to the iPhone over USB; None (cloud route) when that is not possible."""
    try:
        source, name, size = source_route.release_source(db, int(data["releaseId"]))
        if name != data["filename"] or size != data["sizeBytes"] or source.name != name:
            return None
        stage("usb_copy")
        return usb_copy.put_release_video(source, size, source_route.release_sha256(db, int(data["releaseId"])),
                                          db.parent, free=phone_space.free_bytes)
    except usb_copy.PhoneFull as exc:
        raise NeedsOwner(str(exc)) from exc
    except usb_copy.UsbCopyError as exc:
        if phone_space.says_full(str(exc)):
            raise NeedsOwner(phone_space.FULL_MESSAGE) from exc
        print(f"[usb_copy] {exc}; using the cloud route", flush=True)
        return None
    except (source_route.SourceRouteError, OSError) as exc:
        print(f"[usb_copy] {exc}; using the cloud route", flush=True)
        return None


def open_source_file(data: dict, *, db: Path | None = None, clouds: list | None = None, usb: bool = True) -> None:
    """Open the release's exact file through Apple's Files app and leave the iOS share sheet up.

    The file goes over USB into On My iPhone when the phone driver shares its files; else
    Files opens it from the cloud folder this PC syncs it to.
    """
    db = db or source_db()

    def cloud_target():
        try:
            found = source_route.release_route(db, data,
                                               setup_check.detected_cloud_folders() if clouds is None else clouds).files
        except source_route.SourceRouteError as exc:
            raise PhoneUploadError(str(exc)) from exc
        # Files downloads the video and the app exports it: both must fit, before every platform.
        problem = phone_space.room_problem(data["sizeBytes"], phone_space.free_bytes())
        if problem and "could not read" not in problem:
            raise NeedsOwner(problem + " Nothing was posted")
        return found

    target = usb_files_path(data, db) if usb else None
    over_usb = target is not None
    if target is None:
        target = cloud_target()
    stage("files_route")
    try:
        FilesApp(phone, stage=stage).open_file(target, data["sizeBytes"])
    except FilesError as exc:
        if phone_space.says_full(str(exc)):
            raise NeedsOwner(phone_space.FULL_MESSAGE) from exc
        if not over_usb:
            raise PhoneUploadError(str(exc)) from exc
        # Files could not show the USB copy (On My iPhone hidden, or the folder not listed yet):
        # the cloud folder is the second way to the same exact file.
        print(f"[files_route] USB copy not opened ({exc}); trying the cloud folder", flush=True)
        try:
            fallback = cloud_target()
        except PhoneUploadError:
            raise PhoneUploadError(str(exc)) from exc  # no cloud route either: report the first problem
        stage("files_route_cloud")
        try:
            FilesApp(phone, stage=stage).open_file(fallback, data["sizeBytes"])
        except FilesError as second:
            raise PhoneUploadError(str(second)) from second
    stage("ios_share_sheet")


# The share destinations the flows pick, so the video guard is armed before the tap lands.
YOUTUBE_BUNDLE = "com.google.ios.youtube"
FILES_BUNDLE = "com.apple.DocumentsApp"
SHARE_BUNDLES = {"YouTube": YOUTUBE_BUNDLE, "TikTok": "com.zhiliaoapp.musically",
                 "Threads": "com.burbn.barcelona", "Edits": "com.burbn.basel", "Instagram": "com.burbn.instagram"}


def share_landed(name: str, expected_bundle: str, timeout: float = 10) -> None:
    """Wait for the share destination to come forward without asking WDA on a playing screen.

    A destination that opens playing the clip (YouTube's trim, TikTok's editor) refuses
    activeAppInfo; a moving picture is not the still share sheet, so the share has left it,
    and the destination's own first screen (read by pixels) proves which app it is."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if phone.current_app().get("bundleId") == expected_bundle:
                return
        except VideoSurfaceError:
            return
        time.sleep(0.5)
    raise PhoneUploadError(f"Share selection did not open {name}; stop before composing")


def _share_missing(rows: list[dict], name: str) -> bool:
    return not any(row.get("type") == "Cell" and row.get("text", "").casefold() == name.casefold() for row in rows)


def share_read() -> tuple[list[dict], tuple[float, float]]:
    """The share sheet's rows in its own coordinates, and the offset that puts them on the screen."""
    raw = phone.ocr()
    return phone.compact(raw), share_sheet_offset(raw)


def choose_share_app(name: str, *, expected_bundle: str | None = None) -> None:
    bundle = expected_bundle or SHARE_BUNDLES.get(name)
    if pixels_only():
        choose_share_app_by_pixels(name, bundle, expected_bundle)
        return
    # An app iOS does not list is searched for in one direction until the rail stops moving,
    # then the other: the rail can already be scrolled to its end with TikTok clipped off the
    # left edge, and always scrolling toward the right end never finds it.
    sweep, last_rail = "left", None
    for _ in range(14):
        rows, (dx, dy) = share_read()
        if not any(row["text"] == "shareSheet.activity.contentView" for row in rows):
            raise PhoneUploadError("iOS share sheet disappeared before app selection")
        direction, target = share_app_position(rows, name, layout())
        if direction == "left" and target is None and _share_missing(rows, name):
            rail = share_rail_labels(rows, layout())
            if rail == last_rail:
                sweep = "right" if sweep == "left" else "left"
            last_rail, direction = rail, sweep
        # Scroll on the requested app's own row when iOS exposes it; the
        # measured 440 x 956 row is only a fallback while it is off-screen.
        # Below the app rail sits the actions row (Copy, Save Video), so the top row wins.
        rail = [row["y"] for row in rows if row.get("type") == "Cell"
                and 0.3 * layout().height <= row.get("y", -1) <= 0.55 * layout().height]
        rail_y = share_rail_y(rows, name, layout(), min(rail) if rail else layout().reference_point(0, 392)[1])
        if direction == "tap":
            # The share rail keeps scrolling after WDA's swipe returns. Require
            # a second position reading before touching a destination.
            time.sleep(0.9)
            stable_direction, stable = share_app_position(share_read()[0], name, layout())
            if stable_direction != "tap" or stable is None or abs(stable["x"] - target["x"]) > 5:
                continue
            # Armed before the tap: the destination may open straight onto a playing clip, and
            # the very next read (activeAppInfo or a tree) must not be the one that stalls USB.
            if bundle:
                phone.note_front_app(bundle)
            phone.tap(stable["x"] + dx, stable["y"] + dy)
            if expected_bundle:
                share_landed(name, expected_bundle)
            return
        if direction == "right":
            phone.swipe(layout().width * 0.27, rail_y + dy, layout().width * 0.52, rail_y + dy, 0.5)
        else:
            phone.swipe(layout().width * 0.88, rail_y + dy, layout().width * 0.18, rail_y + dy, 0.45)
        time.sleep(1.2)
    raise PhoneUploadError(f"{name} was not safely visible in the iOS share sheet")


ICON_ABOVE_LABEL = 46.0  # points from an app's name in the share rail up to its icon's centre


def share_rail_rows(rows: list[dict]) -> list[dict]:
    """The app rail's name labels in a share sheet read by OCR: the topmost line of three or more
    short texts at one height in the lower two thirds of the screen."""
    height = layout().height
    short = sorted((row for row in rows if 0.33 * height <= row["y"] <= 0.8 * height and len(row["text"]) <= 14),
                   key=lambda row: row["y"])
    for anchor in short:
        line = [row for row in short if abs(row["y"] - anchor["y"]) <= 7]
        if len(line) >= 3:
            return line
    return []


def choose_share_app_by_pixels(name: str, bundle: str | None, expected_bundle: str | None) -> None:
    """Pick ``name`` in the iOS share sheet from a screenshot: its label under the app rail,
    read twice at the same place, then a tap on the icon above it."""
    sweep, last = "left", None
    for _ in range(14):
        rail = share_rail_rows(pixel_rows())
        if not rail:
            raise PhoneUploadError("iOS share sheet disappeared before app selection")
        found = [row for row in rail if row["text"].casefold() == name.casefold()
                 and 0.1 * layout().width <= row["x"] <= 0.9 * layout().width]
        if len(found) == 1:
            time.sleep(0.9)  # the rail keeps gliding after a swipe: read it again before touching
            again = [row for row in share_rail_rows(pixel_rows()) if row["text"].casefold() == name.casefold()]
            if len(again) == 1 and abs(again[0]["x"] - found[0]["x"]) <= 5:
                if bundle:
                    phone.note_front_app(bundle)
                phone.tap(again[0]["x"], again[0]["y"] - ICON_ABOVE_LABEL)
                if expected_bundle:
                    share_landed(name, expected_bundle)
                return
            continue
        labels = tuple(sorted(row["text"] for row in rail))
        if labels == last:
            sweep = "right" if sweep == "left" else "left"
        last = labels
        y = rail[0]["y"] - ICON_ABOVE_LABEL
        if sweep == "right":
            phone.swipe(layout().width * 0.27, y, layout().width * 0.52, y, 0.5)
        else:
            phone.swipe(layout().width * 0.88, y, layout().width * 0.18, y, 0.45)
        time.sleep(1.2)
    raise PhoneUploadError(f"{name} was not safely visible in the iOS share sheet")


def radio_center(image: Image.Image, x: float, y: float) -> tuple[float, float]:
    """The middle of the radio circle beside a label at ``y``, in points.

    A row with a second line of text centres its circle on both lines, below the label itself.
    Without a circle there, the asked place is returned and filled_radio refuses it."""
    sx, sy = image.width / layout().width, image.height / layout().height

    def level(px: int, py: int) -> float:
        return sum(image.getpixel((px, py))[:3]) / 3

    left, right = round((x - 16) * sx), round((x + 16) * sx)
    top, bottom = round((y - 14) * sy), round((y + 22) * sy)
    if left < 0 or top < 0 or right >= image.width or bottom >= image.height:
        return x, y
    background = level(left, round(y * sy))
    drawn = [(px, py) for py in range(top, bottom + 1) for px in range(left, right + 1)
             if abs(level(px, py) - background) >= 80]
    if not drawn:
        return x, y
    xs, ys = [p[0] for p in drawn], [p[1] for p in drawn]
    width, height = (max(xs) - min(xs)) / sx, (max(ys) - min(ys)) / sy
    if not (16 <= width <= 28 and abs(width - height) <= 2):
        return x, y
    return (min(xs) + max(xs)) / 2 / sx, (min(ys) + max(ys)) / 2 / sy


def choose_unlabeled_radio(label: str, *, x: int = 35, exact: bool = True, row_id: str = "") -> None:
    """Use the accessible row label and verify its non-accessible radio circle.

    OCR loses a word as short as "No" beside a filled circle; ``row_id`` finds such a row by id,
    and wait() asks for any other by its name."""
    def row_y() -> int:
        frame = frame_by_id(row_id) if row_id and pixels_only() else None
        return round(frame.y if frame is not None else wait(label, exact=exact)["y"])

    # The row's text does not consistently receive taps; use the circle.
    # Selecting audience can move both rows, so locate the row again after tap.
    y = row_y()
    # The circle sits a fixed number of points from the leading edge on every
    # width; scaling it by screen width moved the samples off the ring.
    selected_x = float(x)
    image = Image.open(BytesIO(phone.screenshot())).convert("RGB")
    circle = radio_center(image, selected_x, y)
    if filled_radio(image, layout(), *circle):
        return
    phone.tap(*circle)
    time.sleep(0.45)
    selected_y = row_y()
    image = Image.open(BytesIO(phone.screenshot())).convert("RGB")
    if not filled_radio(image, layout(), *radio_center(image, selected_x, selected_y)):
        raise PhoneUploadError(f"YouTube radio {label!r} did not show selected")


def radio_selected(label: str, *, x: int = 35, exact: bool = True) -> bool:
    """Read a radio's state from pixels without tapping it."""
    y = round(wait(label, exact=exact)["y"])
    image = Image.open(BytesIO(phone.screenshot())).convert("RGB")
    return filled_radio(image, layout(), *radio_center(image, float(x), y))


def confirm_visibility(choice: str) -> None:
    """YouTube 21.38 can leave the details row on the old value ("Visibility, Private") after a
    change. The picker's radio is the truth: reopen it and read it."""
    if matches(f"Visibility, {choice}"):
        return
    tap("Visibility", exact=False)
    assert_visible("Set visibility")
    selected = radio_selected(choice, exact=False)
    tap("Back")
    assert_visible("Add details")
    if not selected:
        raise PhoneUploadError(f"YouTube visibility is not {choice}; nothing was uploaded")


def open_row(label: str, *, opened, exact: bool = True, settle: float = 2.0) -> None:
    """Open a details row by its accessible label, or by OCR when the app hides it; the next
    screen must prove the tap (``opened()``), or nothing else happens."""
    if matches(label, exact=exact):
        tap(label, exact=exact)
    else:
        png = screen_pixels()
        with Image.open(BytesIO(png)) as image:
            scale = image.width / layout().width
        try:
            line = ocr.find(ocr.read_png(png), label, exact=exact)
        except ocr.OcrError as exc:
            raise PhoneUploadError(f"YouTube row {label!r} not found on screen: {exc}") from exc
        phone.tap(*line.center_points(scale))
    deadline = time.monotonic() + 10
    while not opened():
        if time.monotonic() >= deadline:
            raise PhoneUploadError(f"YouTube row {label!r} did not open its screen; nothing was uploaded")
        time.sleep(settle / 4)


def description_editor_open() -> bool:
    if pixels_only():
        return phone.first_value("**/XCUIElementTypeTextView") is not None
    items = elements_from_tree(phone.ui_tree())
    return any(e.type == "Keyboard" for e in items) and any(e.type == "TextView" for e in items)


def type_description(description: str) -> None:
    """Type line by line with the keyboard's Return key, then read the whole field back."""
    for index, line in enumerate(description.split("\n")):
        if index and pixels_only():
            tap_id("Return")
            time.sleep(0.6)
        elif index:
            keys = [e for e in elements_from_tree(phone.ui_tree()) if e.type == "Button" and e.name == "Return"]
            if len(keys) != 1:
                raise PhoneUploadError("YouTube description keyboard has no single Return key")
            phone.tap(keys[0].x, keys[0].y)
            time.sleep(0.6)
        phone.type_text(line)
        turbo.pause(1.0)
    # After typing, the full tree can leave the text view out while the field shows the exact
    # approved text; the field's own value is then read by an exact lookup. A field that shows
    # other text still stops at once.
    values = [] if pixels_only() else [e.value for e in elements_from_tree(phone.ui_tree()) if e.type == "TextView"]
    for _ in range(4):
        if values:
            break
        exact = phone.first_value("**/XCUIElementTypeTextView")
        values = [] if exact is None else [exact]
        if not values:
            time.sleep(1.0)
    if description not in values:
        raise PhoneUploadError(f"YouTube description does not match the approved text: {values!r}")


def leave_text_editor(expected: str) -> None:
    # First tap may only dismiss the iOS keyboard; second leaves the editor.
    for _ in range(2):
        try:
            if pixels_only():
                tap("Back", timeout=3)
            else:
                back = live_element("Back", "Button")
                phone.tap(back.x, back.y)
        except PhoneUploadError:
            # After typing, the tree can leave out the editor's Back (2026-10-07) as it does the
            # field; the chevron sits at its measured place, and the next screen proves the tap.
            phone.tap(*layout().reference_point(*TRIM_X_POINT))
        if matches(expected):
            return
    assert_visible(expected)


def wait_for_trim_next(timeout: float = 15) -> None:
    """The playing Short can hang WDA's accessibility snapshot AND its screenshot; read go-ios pixels."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        image = Image.open(BytesIO(screen_pixels())).convert("RGB")
        sx, sy = image.width / layout().width, image.height / layout().height
        bright = 0
        total = 0
        for x in range(380, 421, 5):
            for y in range(880, 906, 5):
                # Next is pinned to the bottom-right safe area, not scaled.
                px, py = layout().bottom_right_point(x, y)
                r, g, b = image.getpixel((int(px * sx), int(py * sy)))
                bright += min(r, g, b) > 220
                total += 1
        if bright / total > 0.6:
            return
        time.sleep(0.5)
    if exact_next():
        return  # the button is there by its id; its place or colour changed
    raise PhoneUploadError("YouTube trim Next button did not appear")


def trim_state(rows: list[dict]) -> str | None:
    """Which of YouTube's playing screens is up: "editor", "processing", "trim", or None.

    Both screens play the clip, so these rows are usually OCR of a screenshot: the words are
    compared case- and space-insensitively and "Processing" may carry a percentage."""
    plain = {" ".join(row["text"].split()).casefold() for row in rows if row.get("text")}
    if "swipe up to edit" in plain:
        return "editor"
    if any(text.startswith("processing") for text in plain):
        return "processing"
    trim = trim_words(plain)
    if trim and "next" in plain:
        return "trim"
    # A short clip skips the trim screen, and its editor has no "Swipe up to edit" line.
    if not trim and "add sound" in plain and ("next" in plain or "edit" in plain):
        return "editor"
    return None


def trim_words(plain: set[str]) -> bool:
    """The trim screen's title: "Choose a part of the video" to OCR, "Crop your video" to accessibility."""
    return "choose a part of the video" in plain or "crop your video" in plain


def exact_next() -> list[dict]:
    """YouTube's "Next" by accessibility id: exact, about 0.55 s, and safe on the playing trim and
    editor screens (measured 11 of 11 with the link steady). Empty when the driver cannot ask."""
    lookup = getattr(phone, "elements_by_ids", None)
    if lookup is None:
        return []
    try:
        found = lookup(["Next"])
    except Exception:
        return []
    rows = [{"text": "Next", "x": f["rect"]["x"] + f["rect"]["width"] / 2, "y": f["rect"]["y"] + f["rect"]["height"] / 2}
            for f in found]
    return [row for row in rows if layout().relative_band(row, top=0.75)]


def bottom_next(rows: list[dict]) -> dict:
    """The one "Next" on the bottom quarter: by exact lookup, else from the OCR rows (a playing
    screen's OCR also reads the clip's own words, and one read can miss the button)."""
    found = exact_next()
    if len(found) != 1:
        found = [row for row in rows if " ".join(row["text"].split()).casefold() == "next"
                 and layout().relative_band(row, top=0.75)]
    for _ in range(3):
        if found:
            break
        time.sleep(1.0)
        found = exact_next() or [row for row in matches("Next") if layout().relative_band(row, top=0.75)]
    if len(found) != 1:
        raise PhoneUploadError(f"Expected one YouTube Next button, found {len(found)}; nothing was uploaded")
    return found[0]


UPLOADED_WORDS = ("uploaded to your channel", "upload complete", "uploaded")


def upload_finished(lines: list[str]) -> bool:
    return any(" ".join(line.split()).casefold().startswith(UPLOADED_WORDS) for line in lines)


def published_tile(title: str) -> bool:
    """This Short's tile on the channel page YouTube opens after the final tap. A finished one is
    named "<title>, No views - play Short"; until then the tile carries an arrow and no views."""
    if not title or not pixels_only() or phone.video_in_front():
        return False
    for _, label in phone.names_and_labels('**/XCUIElementTypeAny[`label ENDSWITH "play Short"`]'):
        if label.startswith(title + ", ") and re.fullmatch(r"\S+(?: \S+)? views? - play Short", label[len(title) + 2:]):
            return True
    return False


def wait_for_upload(size_bytes: int, *, title: str = "", clock=time.monotonic, sleep=time.sleep, read=None) -> bool:
    """Keep YouTube in front after the final tap until it shows the upload finished.

    If the run moves on to Instagram right after the tap, iOS pauses
    the backgrounded YouTube and the Short sits as a draft until YouTube is reopened, when it
    shows 'Uploaded to Your Channel'. Only the transfer needs YouTube in front; its processing
    runs on YouTube's side. Nothing is tapped here. Returns False if the time runs out.
    """
    from video_drop import ocr as _ocr
    read = read or (lambda: [line.text for line in _ocr.read_png(screen_pixels())])
    deadline = clock() + upload_linger(size_bytes) * 1.5
    seen = 0
    while clock() < deadline:
        try:
            if upload_finished(read()):
                return True
            seen = seen + 1 if published_tile(title) else 0
            if seen >= 2:
                return True
        except Exception:  # a missed read never ends the wait early
            pass
        sleep(3)
    return False


def advance_trim_to_editor() -> None:
    """Wait through processing and retry only if the trim screen clearly remains."""
    for attempt in range(2):
        # One OCR read of the playing trim screen can miss its "Next"; read again for a
        # few seconds before calling the screen unknown. Nothing is tapped meanwhile.
        deadline = time.monotonic() + 6
        while True:
            rows = screen()
            state = trim_state(rows)
            if state is None and trim_words({" ".join(r["text"].split()).casefold() for r in rows if r.get("text")}) \
                    and exact_next():
                state = "trim"  # OCR read the title and missed the button
            if state in ("editor", "trim") or time.monotonic() >= deadline:
                break
            time.sleep(0.8)
        if state == "editor":
            return
        if state != "trim":
            raise PhoneUploadError(f"YouTube trim changed before Next: {sorted(r['text'] for r in rows)[:20]}")
        target = bottom_next(rows)
        phone.tap(target["x"], target["y"])
        deadline = time.monotonic() + 90
        crop_since = None
        while time.monotonic() < deadline:
            state = trim_state(screen())
            if state == "editor":
                return
            if state == "processing":
                crop_since = None
            elif state == "trim":
                crop_since = crop_since or time.monotonic()
                if time.monotonic() - crop_since > 5:
                    break
            time.sleep(0.8)
    raise PhoneUploadError("YouTube stayed on the trim screen after two verified Next taps")


def leave_editor() -> None:
    """Tap the playing editor's Next, read from pixels, and wait for Add details."""
    target = bottom_next(screen())
    phone.tap(target["x"], target["y"])
    wait("Add details", timeout=20)


# The thumbnail editor's two round buttons: a check mark on a white disc and an X, both icons
# with nothing for OCR to read, measured on the 440 x 956 reference phone.
THUMBNAIL_DONE_ID = "id.metadata.thumbnail_editor.done.button"


def save_thumbnail() -> None:
    """Leave the thumbnail editor with its Done: by id, by its older "Done" text, then by the white
    disc read from pixels. "Add details" showing proves the tap."""
    for _ in range(4):
        if matches("Add details"):
            return
        frame = frame_by_id(THUMBNAIL_DONE_ID) if pixels_only() else None
        if frame is not None:
            phone.tap(frame.x, frame.y)
        elif pixels_only() and youtube_nav.thumbnail_editor(screen_pixels(), layout()):
            phone.tap(*layout().reference_point(*youtube_nav.THUMBNAIL_DONE_POINT))
        else:
            tap("Done", timeout=5 if pixels_only() else 20)
        time.sleep(0.8)
    assert_visible("Add details")


def prepare_youtube(data: dict) -> None:
    choose_share_app("YouTube", expected_bundle="com.google.ios.youtube")
    stage("youtube_trim")
    wait_for_trim_next(120 if data["sizeBytes"] > 500_000_000 else 30)
    advance_trim_to_editor()
    leave_editor()
    stage("youtube_details")
    # YouTube exposes the identity as a combined display-name/handle label.
    # Compare the handle token exactly, not a substring of another handle.
    if pixels_only():
        actual_account = details_handle(screen())
    else:
        labels = [row["text"] for row in screen() if row.get("text")]
        actual_account = youtube_identity(labels)
    if actual_account != data["expectedAccount"].casefold():
        raise PhoneUploadError(f"Wrong YouTube channel: {actual_account}")
    if pixels_only():
        # The thumbnail's pencil is an icon with no text; the preview itself opens the editor.
        assert_visible("Caption your Short", exact=False)
        phone.tap(*layout().reference_point(*THUMBNAIL_POINT))
    else:
        assert_visible("Edit thumbnail", exact=False)
        tap("Edit thumbnail", exact=False)
    # The leftmost frame is the first frame of the clip.
    if pixels_only():
        deadline = time.monotonic() + 15
        frame = frame_by_id("Thumbnail frame selector")
        while frame is None and time.monotonic() < deadline:
            time.sleep(0.5)
            frame = frame_by_id("Thumbnail frame selector")
        if frame is None:
            raise PhoneUploadError("YouTube's thumbnail frame selector did not appear; nothing was uploaded")
        phone.tap(*first_frame_point(frame))
    else:
        assert_visible("Thumbnail frame selector")
        phone.tap(*first_frame_point(live_element("Thumbnail frame selector", "Slider")))
    save_thumbnail()

    if pixels_only():
        tap_id("id.elements.components.metadata_editor.title")
    else:
        tap("id.elements.components.metadata_editor.title")
    phone.type_text(data["title"])
    if pixels_only():
        turbo.pause(1.0)
        if not title_shown(data["title"], screen()):
            raise PhoneUploadError(f"YouTube's title field does not show the approved title: {data['title'][:40]!r}")
    else:
        assert_visible(data["title"])
    tap("Visibility", exact=False)
    assert_visible("Set visibility")
    choose_unlabeled_radio(data["visibility"].capitalize(), exact=False)
    tap("Back")
    confirm_visibility(data["visibility"].capitalize())
    # YouTube remembers the last audience: the row then reads "Audience, No, it's not made for
    # kids" and there is no "Select audience" entry to open.
    if not matches("Audience, No, it's not made for kids", exact=False):
        tap("Select audience" if matches("Select audience") else "Audience", exact=False)
        assert_visible("Select audience")
        choose_unlabeled_radio("No, it's not made for kids")
        tap("Back")
    assert_visible("No, it's not made for kids", exact=False)
    if matches("Show more"):
        tap("Show more")
    # YouTube 21.38 draws these rows but hides them from accessibility:
    # open_row reads them with offline OCR and proves each tap by the screen it opens.
    open_row("Add description", opened=description_editor_open)
    type_description(data["description"])
    leave_text_editor("Add details")
    # The row is hidden on Add details, so its title showing without that header proves the page.
    open_row("Paid promotion & brands",
             opened=lambda: bool(matches("Paid promotion & brands")) and not matches("Add details"))
    choose_unlabeled_radio("No", x=28, row_id="paid_product_placement_setting_no")
    tap("Back")
    assert_visible("Add details")
    # Scroll only the details list; the upload button stays fixed below it.
    phone.swipe(*layout().reference_point(220, 760), *layout().reference_point(220, 380), 0.5)
    turbo.pause(1.2)
    open_row("AI use, Tags", exact=False, opened=lambda: bool(matches("Attributes")) and bool(matches("Add tags")))
    tap("AI use", exact=False)
    assert_visible("AI use")
    choose_unlabeled_radio("No", row_id="No")
    tap("Back")
    assert_visible("Attributes")
    if data["tags"]:
        tap("Add tags")
        phone.type_text(", ".join(data["tags"]) + ",")
        if matches("Tags must have", exact=False):
            raise PhoneUploadError("YouTube rejected one or more tags")
        leave_text_editor("Add details")
    else:
        tap("Back")
    assert_visible("Upload Short")
    stage("ready_to_upload")


def inspect_native_schedule(data: dict, db: Path) -> dict:
    """Read the YouTube Schedule controls without choosing a time or submitting."""
    stage("youtube_schedule_inspection")
    # Preparation ends at the lower metadata fields; return to Visibility.
    for _ in range(5):
        if matches("Visibility", exact=False):
            break
        phone.swipe(*layout().reference_point(220, 300),
                    *layout().reference_point(220, 780), 0.55)
    tap("Visibility", exact=False)
    assert_visible("Set visibility")
    candidates = [row for row in matches("Schedule")
                  if layout().relative_band(row, top=0.3, bottom=0.8)]
    if len(candidates) != 1:
        raise PhoneUploadError("YouTube Schedule control is missing or ambiguous")
    before = tuple(sorted(row["text"] for row in screen() if row.get("text")))
    phone.tap(candidates[0]["x"], candidates[0]["y"])
    if phone.current_app().get("bundleId") != "com.google.ios.youtube":
        raise PhoneUploadError("YouTube left the foreground during schedule inspection")
    deadline = time.monotonic() + 12
    previous = None
    while time.monotonic() < deadline:
        rows = screen()
        visible = tuple(sorted(row["text"] for row in rows if row.get("text")))
        if visible != before and visible == previous:
            break
        previous = visible
        time.sleep(0.4)
    else:
        raise PhoneUploadError("YouTube Schedule did not open; the visibility screen is still showing")
    screenshot = phone.screenshot()
    if tuple(sorted(row["text"] for row in screen() if row.get("text"))) != visible:
        raise PhoneUploadError("YouTube Schedule screen changed during capture; inspect it again")
    evidence_dir = db.parent / "schedule-inspection"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    stem = evidence_dir / f"youtube-{data['releaseId']}-{stamp}"
    stem.with_suffix(".png").write_bytes(screenshot)
    stem.with_suffix(".json").write_text(json.dumps({
        "releaseId": data["releaseId"], "account": data["expectedAccount"],
        "plannedSlot": data["scheduledAt"], "rows": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"kind": "schedule_inspection", "releaseId": data["releaseId"],
            "account": data["expectedAccount"], "plannedSlot": data["scheduledAt"],
            "screenshot": str(stem.with_suffix(".png")), "rows": str(stem.with_suffix(".json")),
            "message": "Native Schedule controls captured; no upload or schedule was submitted"}


def final_button(expected: str) -> dict:
    """Upload Short, with the approved channel on the same screen. The last check before the tap."""
    if pixels_only():
        # Preparation ends on the lower rows of the list; the channel sits near its top.
        for _ in range(3):
            if any(HANDLE.search(row.get("text", "")) for row in screen()):
                break
            phone.swipe(*layout().reference_point(220, 380), *layout().reference_point(220, 760), 0.5)
            turbo.pause(1.2)
        shown = details_handle(screen())
    else:
        shown = youtube_identity([row["text"] for row in screen() if row.get("text")])
    if shown != expected.casefold():
        raise PhoneUploadError("YouTube channel changed before Upload Short")
    upload = matches("Upload Short")
    if len(upload) != 1:
        raise PhoneUploadError("Upload Short button is missing or ambiguous")
    return upload[0]


def final_tap(driver, x: float, y: float, app: str) -> None:
    """The one tap that can publish. It is already recorded as unconfirmed and is never repeated."""
    try:
        # Looked at just before the tap was recorded; a second look here could only lose the tap.
        (driver._driver if isinstance(driver, phone_owner.Guarded) else driver).tap(x, y)
    except Exception as exc:
        raise PhoneUploadError(f"{app}'s final tap is uncertain; check the account before any retry") from exc


def submit_upload(button: dict, data: dict) -> bool:
    """The one Upload Short tap, already recorded as unconfirmed; never repeated, whatever happens.
    True when YouTube showed the upload finished."""
    linger = upload_linger(data.get("sizeBytes", 0))
    try:
        # YouTube uploads on its own after this tap; shield the link for that long.
        with busy("YouTube upload", 30 + linger * 1.5, linger=linger):
            # Nothing force-quits a frozen YouTube while this upload may still run.
            note_upload(YOUTUBE_BUNDLE, linger * 3)
            final_tap(phone, button["x"], button["y"], "YouTube")
            repair.composer_closed(YOUTUBE_BUNDLE)
            uploaded = wait_for_upload(data.get("sizeBytes", 0), title=data.get("title", ""))
            if uploaded:
                clear_upload(YOUTUBE_BUNDLE)
            return uploaded
    except Exception as exc:
        raise PhoneUploadError("YouTube final tap is uncertain; check the channel before any retry") from exc


@phone_lock.locked("YouTube")
def run(release: str, db: Path, *, commit: bool = False, resume_share: bool = False,
        inspect_schedule: bool = False) -> dict:
    if commit and inspect_schedule:
        raise PhoneUploadError("Schedule inspection cannot submit an upload")
    if commit and os.environ.get("VIDEO_DROP_TEST_MODE") == "1":
        raise PhoneUploadError("Posting is disabled in this test session")
    set_source_db(db)
    with Store(db, load_targets(db.parent)) as store:
        if release.isdecimal():
            data = youtube_input(store, int(release))
        else:
            manifest = json.loads(Path(release).read_text(encoding="utf-8"))
            data = verify_youtube_manifest(store, manifest)
        if commit and data["deliveryMode"] != "post_now":
            raise PhoneUploadError("A scheduled release goes through scripts/phone_youtube_schedule.py; "
                                   "choose Post now for an immediate upload")
        if inspect_schedule:
            if data["deliveryMode"] != "schedule" or not data["scheduledAt"]:
                raise PhoneUploadError("Reserve a future slot before inspecting YouTube Schedule")
            slot = datetime.fromisoformat(data["scheduledAt"])
            if slot.tzinfo is None or slot <= datetime.now(timezone.utc):
                raise PhoneUploadError("The planned YouTube slot has passed; reserve a future slot")
        if data["visibility"] not in ("private", "unlisted", "public"):
            raise PhoneUploadError("Invalid YouTube visibility")
        if not isinstance(data["tags"], list) or not all(isinstance(tag, str) and tag for tag in data["tags"]):
            raise PhoneUploadError("Invalid YouTube tags")

        connect_sidetap()
        wake(phone, "YouTube")

        def work(attempt: repair.Attempt) -> dict | None:
            with busy("YouTube preparation", 900):
                if resume_share and attempt.number == 1:
                    assert_share_sheet(data, timeout=8)
                else:
                    layout(refresh=True)
                    ensure_youtube_channel(data["expectedAccount"], by_tabs=attempt.failed_in("youtube_account"))
                    open_source_file(data)
                repair.composer_opened(YOUTUBE_BUNDLE, data["releaseId"])
                prepare_youtube(data)
                if inspect_schedule:
                    return inspect_native_schedule(data, db)
                return final_button(data["expectedAccount"]) if commit else None

        with run_guards(phone, store.phone_checks()), \
                turbo.session(db.parent, "youtube", data["expectedAccount"], live=pixels_only()):
            upload = prepare_run(work, app="YouTube", bundles=(YOUTUBE_BUNDLE,), store=store,
                                 release_id=data["releaseId"], platform="youtube")
            if inspect_schedule:
                return upload
            if not commit:
                return {"kind": "ready", "releaseId": data["releaseId"], "account": data["expectedAccount"]}
            store.mark_unconfirmed(data["releaseId"], "youtube", expected_revision=data["revisionHash"])
            uploaded = submit_upload(upload, data)
            return {"kind": "unconfirmed", "releaseId": data["releaseId"],
                    "account": data["expectedAccount"], "uploaded": uploaded,
                    "message": ("Final tap sent and YouTube showed the upload finished; check the native "
                                "receipt before any retry" if uploaded else
                                "Final tap sent, but YouTube had not shown 'Uploaded' when the wait ended; "
                                "open YouTube so it can finish, and check before any retry")}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("release", help="Release ID or an exact legacy manifest path")
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("VIDEO_DROP_STATE", Path(__file__).resolve().parent.parent / ".state")) / "video-drop.sqlite")
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--resume-share", action="store_true")
    parser.add_argument("--inspect-schedule", action="store_true",
                        help="Capture the native Schedule screen; never submit")
    args = parser.parse_args()
    print(json.dumps(run(args.release, args.db, commit=args.commit,
                         resume_share=args.resume_share, inspect_schedule=args.inspect_schedule)))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PhoneUploadError, FocusError, WDAError, OSError, ValueError) as exc:
        print(json.dumps({"kind": "error", "message": str(exc)}), file=sys.stderr)
        raise SystemExit(1) from None
