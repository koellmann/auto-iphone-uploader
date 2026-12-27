"""Share one authorized video from OneDrive to TikTok on the iPhone and post it.

TikTok has no scheduler on the operator's account, so Schedule mode posts it
from this app at the slot (see video_drop/slot_posts.py) and Post now posts it
immediately. The flow is OneDrive -> iOS share sheet -> TikTok -> Video ->
Next -> description -> cover check -> Post.

Two controls are not in the accessibility tree and use measured points moved
by the PhoneLayout safe-area helpers:

- "Video" in TikTok's share sheet. The sheet is a remote view drawn by
  TikTok's extension; WDA sees only the host app behind it. The sheet sits on
  the bottom safe area and splits its width between its buttons, so the point
  keeps its height above that edge and scales across the width
  (``bottom_sheet_point``).
- "Next" in TikTok's editor. The clip plays there and a tree read can hang
  WDA, so the editor is never read. Next is pinned to the bottom-right safe
  area (``bottom_right_point``), like YouTube's trim Next.

Every other control comes from the live tree. Because the Next point is inside
the Post button of the screen that follows, TikTok is force-quit before each
try (no stale composer can be showing) and Next is tapped once in each.

The account is proven on its own profile page, opened by its link and read by pixels only: the
link skips the feed that plays on a cold start and freezes the driver.

The cover must be the video's first frame, compared against a screenshot that
is kept as evidence; otherwise the run stops. A final tap is recorded as
unconfirmed before it happens and is never replayed. Without --commit, stop
at the fully checked composer.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from video_drop import failure_capture, phone_lock, phone_owner, repair, turbo  # noqa: E402

from video_drop.core import Store, digest, utc_now  # noqa: E402
from video_drop.accounts import load_targets, require_target  # noqa: E402
from video_drop.instagram_schedule import first_frame  # noqa: E402
from video_drop.phone_focus import optional_focus, run_guards  # noqa: E402
from video_drop.phone_link import release_frozen_app  # noqa: E402
from video_drop.phone_ui import PhoneLayout  # noqa: E402
from video_drop.phone.helpers import VideoSurfaceError  # noqa: E402
from video_drop.screens.snapshot import Element, Snapshot, elements_from_tree  # noqa: E402
from scripts import phone_youtube as share  # noqa: E402

phone = share.phone
TIKTOK_BUNDLE = "com.zhiliaoapp.musically"
DESCRIPTION = "Add description..."
# Measured on the 440 x 956 reference phone (iPhone 16 Pro Max).
VIDEO_POINT = (155.0, 828.0)
NEXT_POINT = (325.0, 896.0)
SHEET_SETTLE = 6.0
EDITOR_SETTLE = 10.0
# Recorded post screen vs its source: first frame 2.7; frames 1-10 s into the same clip 10.5-13.8.
COVER_LIMIT = 8.0
# The cover editor's marker stands at 41 pt on the first frame and moves about 10 pt a second in a 30 s clip.
COVER_START = 43.0
# Keyboard-up Post pill: 56 pt wide, 16 pt from the trailing edge.
POST_PILL_WIDTH = 56.0
POST_PILL_INSET = 16.0


def release_input(store: Store, release_id: int) -> dict:
    release = store.release(release_id)
    destination = next(d for d in release["destinations"] if d["platform"] == "tiktok")
    if destination["status"] != "pending":
        raise share.PhoneUploadError("TikTok is already attempted; check the account before any retry")
    require_target(store.account_targets, "tiktok", destination["account"])
    if not destination["revision_hash"]:
        raise share.PhoneUploadError("TikTok text was not approved in Auto iPhone Uploader")
    revision = store._revision_hash("tiktok", destination["account"], destination["title"],
                                    destination["description"], destination["tags"], destination["visibility"])
    if revision != destination["revision_hash"]:
        raise share.PhoneUploadError("TikTok text changed after approval")
    source = Path(release["source_path"])
    if source.name != release["source_name"] or not source.is_file() or source.stat().st_size != release["file_size"]:
        raise share.PhoneUploadError("Source filename or size changed")
    if digest(source) != release["sha256"]:
        raise share.PhoneUploadError("Source content changed")
    caption = destination["description"]
    if not caption.strip():
        raise share.PhoneUploadError("TikTok caption is empty")
    if not re.search(r"(?<!\w)#fyp(?!\w)", caption, re.IGNORECASE):
        raise share.PhoneUploadError("TikTok caption must keep its #fyp hashtag")
    return {"releaseId": release_id, "filename": source.name, "sizeBytes": release["file_size"],
            "sourcePath": str(source), "account": destination["account"].lstrip("@"), "caption": caption,
            "revisionHash": destination["revision_hash"], "deliveryMode": release["delivery_mode"],
            "scheduledAt": release["scheduled_at"]}


def cover_reference(frame: Image.Image) -> Image.Image:
    """The source's first frame, shrunk once for repeated crops; a blank frame cannot prove a cover."""
    frame = frame.convert("RGB")
    frame = frame.resize((360, max(1, round(360 * frame.height / frame.width))))
    if min(ImageStat.Stat(frame).stddev) < 5:
        raise share.PhoneUploadError("The first frame has too little detail to verify TikTok's cover; nothing was posted")
    return frame


def cover_match(screenshot: Image.Image, frame: Image.Image, preview: Element, edit_cover: Element,
                layout: PhoneLayout) -> dict:
    """Compare TikTok's cover card with the first frame, between its "Preview" and "Edit cover" overlays.

    The card fills its box with the centered frame. Its edges are a few points
    outside those two labels, so a small range of card sizes around them is
    searched and the closest one must still be within COVER_LIMIT.
    """
    frame = frame.convert("RGB")
    band = (edit_cover.left + 4, preview.top + preview.height + 4,
            edit_cover.left + edit_cover.width - 4, edit_cover.top - 4)
    if band[2] - band[0] < 40 or band[3] - band[1] < 40:
        raise ValueError("TikTok's cover card is too small to compare")
    sx, sy = screenshot.width / layout.width, screenshot.height / layout.height
    shown = screenshot.convert("RGB").crop((round(band[0] * sx), round(band[1] * sy),
                                            round(band[2] * sx), round(band[3] * sy))).resize((64, 64))
    fw, fh = frame.size
    best: tuple[float, tuple[float, float, float, float]] | None = None
    for card_width in range(round(edit_cover.width), round(edit_cover.width) + 25, 2):
        for top_pad in range(0, 17, 2):
            for bottom_pad in range(0, 15, 2):
                top, bottom = preview.top - top_pad, edit_cover.top + edit_cover.height + bottom_pad
                scale = max(card_width / fw, (bottom - top) / fh)
                cx, cy = edit_cover.x, (top + bottom) / 2
                box = (fw / 2 + (band[0] - cx) / scale, fh / 2 + (band[1] - cy) / scale,
                       fw / 2 + (band[2] - cx) / scale, fh / 2 + (band[3] - cy) / scale)
                if box[0] < 0 or box[1] < 0 or box[2] > fw or box[3] > fh:
                    continue
                expected = frame.crop(tuple(round(value) for value in box)).resize((64, 64))
                score = sum(ImageStat.Stat(ImageChops.difference(shown, expected)).mean) / 3
                if best is None or score < best[0]:
                    best = score, (edit_cover.x - card_width / 2, top, edit_cover.x + card_width / 2, bottom)
    if best is None:
        raise ValueError("TikTok's cover card does not fit the video frame")
    score, card = best
    if score > COVER_LIMIT:
        raise ValueError(f"TikTok's cover is not the first frame (difference {score:.1f})")
    return {"difference": round(score, 1), "card": [round(value, 1) for value in card]}


def post_button(snapshot: Snapshot, screenshot: Image.Image | None = None) -> Element:
    """The one Post button a finger can reach: on screen and not under the keyboard."""
    keyboards = [e for e in snapshot.elements
                 if (e.type == "Keyboard" or (e.type == "Key" and e.name == "space")) and e.height > 0]
    keyboard_top = min((e.top for e in keyboards), default=snapshot.height)
    found = {(e.left, e.top, e.width, e.height): e for e in snapshot.elements
             if e.type == "Button" and e.label == "Post"
             and 0 <= e.left and e.left + e.width <= snapshot.width
             and 0 <= e.top and e.top + e.height <= keyboard_top}
    if not found and keyboards and screenshot is not None:
        return keyboard_post_pill(snapshot, screenshot)
    if len(found) != 1:
        raise share.PhoneUploadError(f"Expected one reachable TikTok Post button, found {len(found)}; nothing was posted")
    return next(iter(found.values()))


def keyboard_post_pill(snapshot: Snapshot, screenshot: Image.Image) -> Element:
    """With the keyboard up, TikTok draws Post as a red pill on the Back row, outside the tree.

    Recorded on 440 x 956 (fixtures/tiktok/post-keyboard-*): the pill spans 368-424 pt on
    Back's row. It sits a fixed inset from the trailing edge, so it is placed from the live
    Back button and proven by its red fill on both sides of the white "Post" text.
    """
    back = one(snapshot, "Back", "Button")
    pill = Element("Button", "Post", "Post", "", snapshot.width - POST_PILL_INSET - POST_PILL_WIDTH,
                   back.top, POST_PILL_WIDTH, back.height)
    rgb = screenshot.convert("RGB")
    sx, sy = screenshot.width / snapshot.width, screenshot.height / snapshot.height
    for x in (pill.left + 6, pill.left + pill.width - 6):
        r, g, b = rgb.getpixel((int(x * sx), int(pill.y * sy)))
        if not (r > 200 and g < 110 and b < 140):
            raise share.PhoneUploadError("TikTok's Post pill is not where it was recorded; nothing was posted")
    return pill


def one(snapshot: Snapshot, label: str, kind: str) -> Element:
    found = {(e.left, e.top, e.width, e.height): e for e in snapshot.elements
             if e.type == kind and e.label == label}
    if len(found) != 1:
        raise share.PhoneUploadError(f"Expected one {label!r} in TikTok, found {len(found)}")
    element = next(iter(found.values()))
    if not (0 <= element.x <= snapshot.width and 0 <= element.y <= snapshot.height):
        raise share.PhoneUploadError(f"TikTok {label!r} is outside the screen")
    return element


def cover_top(snapshot: Snapshot) -> Element:
    """What marks the top of the cover card: "Preview" inside it, or, since TikTok moved that word to
    the page's header, the card's own edge. The card is 3:4 and reaches 8 points past "Edit cover"."""
    edit = one(snapshot, "Edit cover", "Button")
    if any(e.type == "StaticText" and e.label == "Preview" for e in snapshot.elements):
        return one(snapshot, "Preview", "StaticText")
    width = edit.width + 16
    return Element("Other", "Cover", "Cover", "", edit.left, edit.top + edit.height + 8 - width * 4 / 3, edit.width, 0.0)


def composer_ready(snapshot: Snapshot, caption: str, screenshot: Image.Image | None = None) -> Element:
    """The post screen with exactly the approved caption and one reachable Post button."""
    if snapshot.app != TIKTOK_BUNDLE:
        raise share.PhoneUploadError("TikTok is not in front; nothing was posted")
    field = one(snapshot, DESCRIPTION, "TextView")
    if field.value != caption:
        raise share.PhoneUploadError(f"TikTok description does not match the approved text: {field.value!r}")
    one(snapshot, "Edit cover", "Button")
    return post_button(snapshot, screenshot)


def live() -> Snapshot:
    layout = share.layout()
    return Snapshot(layout.width, layout.height,
                    share.still_named((DESCRIPTION, "Edit cover", "Preview", "Post", "Back", "(publishPageBackButton)", "space"),
                                      0.0, driver=phone) if share.pixels_only()
                    else elements_from_tree(phone.ui_tree()),
                    app=str(phone.current_app().get("bundleId", "")))


def screen_image() -> Image.Image:
    # The editor and post screen keep the clip playing; go-ios pixels never queue behind WDA.
    return Image.open(BytesIO(share.screen_pixels()))


POST_SCREEN_WORDS = ("add description", "can view this post", "drafts")


def post_screen_by_pixels() -> bool:
    """Two of the post screen's words in a go-ios screenshot; the editor shows none of them."""
    texts = [row["text"].casefold() for row in share.pixel_rows()]
    return sum(any(word in text for text in texts) for word in POST_SCREEN_WORDS) >= 2


def wait_for_post_screen(timeout: float = 30) -> Snapshot:
    """Read the post screen once the editor's full-screen clip is gone; never read the editor.

    The editor keeps the clip playing until Next lands, and a tree read there is the snapshot
    that hangs WDA (docs/link-root-cause.md 0.4b, 0.6). Two go-ios frames decide first; the
    post screen's cover card is a still first frame on ~4% of the screen, under the threshold.
    """
    deadline = time.monotonic() + timeout
    while True:
        # Two still-looking frames are not enough: on 2026-10-07 the editor passed that test and
        # the tree read hung the USB link. The post screen's own words, read from pixels, come first.
        playing = phone.video_in_front() or not post_screen_by_pixels()
        if not playing:
            try:
                snapshot = live()
            except VideoSurfaceError:
                playing = True  # ui_tree's own frames saw it move: still the editor
            else:
                try:
                    one(snapshot, DESCRIPTION, "TextView")
                    one(snapshot, "Edit cover", "Button")
                    return snapshot
                except share.PhoneUploadError:
                    pass
        if time.monotonic() >= deadline:
            if playing:
                raise share.PhoneUploadError("TikTok's editor is still playing after Next; nothing was posted")
            raise share.PhoneUploadError("TikTok's post screen did not appear after Next; nothing was posted")
        time.sleep(1)


def cover_marker(screenshot: Image.Image, layout: PhoneLayout) -> tuple[float, float]:
    """The middle of the red frame on the cover editor's film strip, in points."""
    rgb = screenshot.convert("RGB")
    sx, sy = rgb.width / layout.width, rgb.height / layout.height
    left, top = layout.reference_point(14.0, 750.0)
    right, bottom = layout.reference_point(362.0, 820.0)
    red = [(x, y) for y in range(round(top * sy), round(bottom * sy), 2)
           for x in range(round(left * sx), round(right * sx), 2)
           for r, g, b in [rgb.getpixel((x, y))] if r > 235 and 20 < g < 75 and 55 < b < 115]
    xs, ys = [x for x, _ in red], [y for _, y in red]
    if len(red) < 100 or not 25 <= (max(xs) - min(xs)) / sx <= 60:
        raise share.PhoneUploadError("TikTok's cover editor shows no frame marker; nothing was posted")
    return (min(xs) + max(xs)) / 2 / sx, (min(ys) + max(ys)) / 2 / sy


def choose_first_frame(edit_cover: Element) -> Snapshot:
    """TikTok picks a cover from about two seconds in; drag its marker to the start and save."""
    phone.tap(edit_cover.x, edit_cover.y)
    deadline = time.monotonic() + 15
    while True:
        rows = {row["text"].strip(): row for row in share.pixel_rows()}
        if "Save" in rows and "Cancel" in rows:
            break
        if time.monotonic() >= deadline:
            raise share.PhoneUploadError("TikTok's cover editor did not open; nothing was posted")
        time.sleep(1)
    layout = share.layout()
    x, y = cover_marker(screen_image(), layout)
    phone.swipe(x, y, layout.reference_point(8.0, 784.0)[0], y, 0.8)
    time.sleep(1.5)
    # Frames of a dark clip look alike to cover_match, so the marker itself has to stand at the start.
    if cover_marker(screen_image(), layout)[0] > layout.reference_point(COVER_START, 784.0)[0]:
        raise share.PhoneUploadError("TikTok's cover marker did not reach the first frame; nothing was posted")
    phone.tap(rows["Save"]["x"], rows["Save"]["y"])
    time.sleep(2)
    return wait_for_post_screen()


def evidence_stem(evidence_dir: Path, release_id: int) -> Path:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    return evidence_dir / f"tiktok-{release_id}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"


def profile_account(rows: list[dict], height: float) -> str | None:
    """The one @handle in the upper half of a TikTok profile, when the page is the signed-in
    account's own: only that one offers "TikTok Studio"."""
    if not any("tiktok studio" in row["text"].casefold() for row in rows):
        return None
    handles = {match.group(0).casefold() for row in rows if row["y"] < height / 2
               for match in [share.HANDLE.search(row["text"])] if match}
    return handles.pop() if len(handles) == 1 else None


def ensure_tiktok_account(expected: str) -> None:
    """TikTok posts to whichever account is active, so prove it before anything is opened there.

    The profile is opened by its link: TikTok's normal start plays the feed, which freezes the
    driver. Another account's page has no "TikTok Studio" and stops the run."""
    share.stage("tiktok_account")
    expected = "@" + expected.lstrip("@").casefold()
    phone.press_home()
    phone.close_app(TIKTOK_BUNDLE)
    time.sleep(0.6)
    phone.open_url("https://www.tiktok.com/" + expected)
    phone.note_front_app(TIKTOK_BUNDLE)
    deadline = time.monotonic() + 20
    while True:
        rows = share.pixel_rows()
        if profile_account(rows, share.layout().height) == expected:
            return
        if time.monotonic() >= deadline:
            raise share.NeedsOwner(f"TikTok is not signed in to {expected}; switch to that account on the phone. "
                                   f"Nothing was posted. The screen shows {[row['text'] for row in rows][:14]}", look_again=True)
        time.sleep(1)


def open_share_sheet(data: dict) -> None:
    """The approved account proven active, then the exact file in the iOS share sheet."""
    share.layout(refresh=True)
    ensure_tiktok_account(data["account"])
    # A composer left open by an earlier stop could sit under the measured Next point, and a driver
    # frozen by the feed only answers again once TikTok is gone.
    phone.close_app(TIKTOK_BUNDLE)
    share.recover_link()
    share.open_source_file(data)


def leave_tiktok() -> None:
    """Home Screen over USB (no WDA), then close TikTok so the next attempt starts clean."""
    try:
        from video_drop.phone import device
        release_frozen_app(device.ios_path())
        phone_owner.at_home()
        subprocess.run([device.ios_path(), "kill", TIKTOK_BUNDLE], capture_output=True, timeout=30)
    except Exception:
        return  # TikTok may still be in front: the video guard stays on
    phone.note_front_app(None)


def compose(data: dict, frame: Image.Image, evidence_dir: Path) -> dict:
    """Open TikTok's composer, prove the cover, and enter the caption."""
    layout = share.layout()
    share.choose_share_app("TikTok")
    # A share sheet, not open_app(), put TikTok in front: tell ui_tree()'s video guard, so no
    # tree read lands on its playing editor (it refuses with VideoSurfaceError instead).
    phone.note_front_app(TIKTOK_BUNDLE)
    time.sleep(SHEET_SETTLE)
    phone.tap(*layout.bottom_sheet_point(*VIDEO_POINT))
    # TikTok's editor plays the clip, and asking WDA which app is in front there freezes it
    # until iOS kills the runner. Wait blind; the post screen check proves it.
    share.stage("tiktok_editor")
    time.sleep(EDITOR_SETTLE)
    phone.tap(*layout.bottom_right_point(*NEXT_POINT))
    snapshot = wait_for_post_screen()
    share.stage("tiktok_post_screen")

    # Cover gate: first frame, proven from a stored screenshot, before any text or final tap.
    # The post screen keeps the clip playing, which wedges WDA's screenshot; go-ios pixels do not queue behind it.
    stem = evidence_stem(evidence_dir, data["releaseId"])
    share.stage("tiktok_cover")
    snapshot = choose_first_frame(one(snapshot, "Edit cover", "Button"))
    png = share.screen_pixels()
    stem.with_name(stem.name + "-cover.png").write_bytes(png)
    with Image.open(BytesIO(png)) as screenshot:
        if abs(screenshot.width / screenshot.height - layout.width / layout.height) > 0.01:
            raise share.PhoneUploadError("TikTok screenshot does not match the iPhone screen; nothing was posted")
        try:
            match = cover_match(screenshot, frame, cover_top(snapshot), one(snapshot, "Edit cover", "Button"), layout)
        except ValueError as exc:
            raise share.PhoneUploadError(f"{exc}; nothing was posted") from exc
    record = {"releaseId": data["releaseId"], "platform": "tiktok", "revisionHash": data["revisionHash"],
              "cover": match, "screenshot": stem.name + "-cover.png"}
    stem.with_name(stem.name + "-cover.json").write_text(json.dumps(record, indent=2), encoding="utf-8")

    field = one(snapshot, DESCRIPTION, "TextView")
    if field.value not in ("", DESCRIPTION):
        raise share.PhoneUploadError("TikTok's description already has text; nothing was posted")
    phone.tap(field.x, field.y)
    turbo.pause(1.5)
    phone.type_text(data["caption"])
    turbo.pause(2)
    composer_ready(live(), data["caption"], screen_image())
    return {**record, "evidence": str(stem.with_name(stem.name + "-cover.png"))}


@phone_lock.locked("TikTok")
def run(release_id: int, db: Path, *, commit: bool = False, not_after: datetime | None = None) -> dict:
    """Use the native TikTok composer for one confirmed release."""
    if commit and os.environ.get("VIDEO_DROP_TEST_MODE") == "1":
        raise share.PhoneUploadError("Posting is disabled in this test session")
    share.set_source_db(db)
    with Store(db, load_targets(db.parent)) as store:
        data = release_input(store, release_id)
        try:
            frame = cover_reference(first_frame(Path(data["sourcePath"])))
        except ValueError as exc:
            raise share.PhoneUploadError(f"{exc}; nothing was posted") from exc
        share.connect_sidetap()
        global phone
        phone = share.phone
        share.wake(phone, "TikTok")

        def work(attempt) -> tuple[dict, Element]:
            with share.busy("TikTok preparation", 900):
                open_share_sheet(data)
                evidence = compose(data, frame, db.parent / "evidence")
                return evidence, composer_ready(live(), data["caption"], screen_image())

        with run_guards(phone, store.phone_checks()), \
                turbo.session(db.parent, "tiktok", data["account"], live=share.pixels_only()):
            evidence, post = share.prepare_run(work, app="TikTok", bundles=(TIKTOK_BUNDLE,), store=store,
                                               release_id=release_id, platform="tiktok")
            if not commit:
                return {"kind": "ready", "platform": "tiktok", "releaseId": release_id, "cover": evidence["cover"]}
            if not_after is not None and utc_now() > not_after:
                raise share.PhoneUploadError("The slot's posting window closed during preparation; nothing was posted")
            # Record uncertainty before the final tap. A WDA timeout after this
            # point can mean a successful post, so the script cannot replay it.
            store.mark_unconfirmed(release_id, "tiktok", expected_revision=data["revisionHash"])
            # TikTok uploads after the tap and opens its playing feed, which freezes WDA:
            # shield the link for the upload, read nothing, and leave the feed for the Home Screen.
            with share.busy("TikTok upload", 30, linger=share.upload_linger(data["sizeBytes"])):
                share.note_upload(TIKTOK_BUNDLE, share.upload_linger(data["sizeBytes"]) * 3)
                share.final_tap(phone, post.x, post.y, "TikTok")
                try:
                    time.sleep(20)
                    from video_drop.phone import device
                    if not phone_owner.taken():
                        release_frozen_app(device.ios_path())
                        phone_owner.at_home()
                except Exception:
                    pass
            return {"kind": "unconfirmed", "platform": "tiktok", "releaseId": release_id,
                    "cover": evidence["cover"],
                    "message": "Final tap sent; check the TikTok profile for the post before any retry"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_id", type=int)
    parser.add_argument("--db", type=Path, default=ROOT / ".state" / "video-drop.sqlite")
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.release_id, args.db, commit=args.commit)))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"kind": "error", "message": str(exc)}), file=sys.stderr)
        raise SystemExit(1) from None
