"""Observed, reversible YouTube navigation used before account checks."""

from __future__ import annotations

import time

from io import BytesIO

from PIL import Image

from . import ocr, repair
from .phone.helpers import VideoSurfaceError
from .phone_ui import PhoneLayout

YOUTUBE = "com.google.ios.youtube"


# Set by a live run on a phone where a whole-screen tree read drops the USB link (iOS 27.2).
PIXELS_ONLY = False


def visible_rows(phone) -> list[dict]:
    """On-screen rows from the tree, or from OCR of a go-ios screenshot while YouTube plays.

    YouTube opens on its Home feed, whose previews autoplay: the driver refuses the
    accessibility read there (VideoSurfaceError), so that screen is read from pixels only."""
    layout = PhoneLayout.from_info(phone.screen_info())
    try:
        if PIXELS_ONLY:
            raise VideoSurfaceError("pixels only")
        rows = phone.compact(phone.ocr())
    except VideoSurfaceError:
        from .phone import capture

        try:
            rows = ocr.screen_rows(capture.pixels_png(), layout.width)
        except ocr.OcrError as exc:
            raise ValueError(f"YouTube is playing video and OCR could not read it: {exc}") from exc
    return [row for row in rows if layout.contains(row)]


def pixel_rows(phone) -> list[dict]:
    """The screen's rows by OCR of a go-ios screenshot, for screens the tree does not show."""
    from .phone import capture

    layout = PhoneLayout.from_info(phone.screen_info())
    try:
        rows = ocr.screen_rows(capture.pixels_png(), layout.width)
    except ocr.OcrError as exc:
        raise ValueError(f"YouTube's screen could not be read by OCR: {exc}") from exc
    return [row for row in rows if layout.contains(row)]


# YouTube restores an unfinished upload's trim screen when it reopens; that screen
# plays the clip, so it is read by OCR and its X (an icon) is tapped at its measured place:
# (20, 86) points on the 440 x 956 reference phone.
TRIM_X = "trim X (measured)"
TRIM_X_POINT = (20.0, 86.0)


# The thumbnail editor of an unfinished upload: a check mark on a white disc and an X on a dark
# one, with no text for OCR. Its controls are looked up by id first.
THUMBNAIL_BACK_ID = "id.metadata.thumbnail_editor.back.button"
DETAILS_BACK_ID = "id.elements.components.metadata_editor.app_bar.back_button"
THUMBNAIL_BACK_POINT = (32.0, 98.0)
THUMBNAIL_DONE_POINT = (408.0, 98.0)


def thumbnail_editor(png: bytes, layout: PhoneLayout) -> bool:
    """Is the thumbnail editor up? Its white disc with a dark check mark, top right, from pixels."""
    with Image.open(BytesIO(png)) as image:
        grey = image.convert("L")
    sx, sy = grey.width / layout.width, grey.height / layout.height
    x, y = layout.reference_point(*THUMBNAIL_DONE_POINT)

    def light(radius: float) -> list[bool]:
        steps = range(-6, 7)
        return [grey.getpixel((int((x + dx * radius / 6) * sx), int((y + dy * radius / 6) * sy))) > 215
                for dx in steps for dy in steps if dx * dx + dy * dy <= 36]

    disc, mark = light(17.0), light(8.0)
    outside = [grey.getpixel((int((x + dx) * sx), int((y + dy) * sy))) > 215
               for dx, dy in ((-24, 0), (0, -25), (0, 25), (-18, -18), (-18, 18))]
    return sum(disc) / len(disc) > 0.75 and not all(mark) and sum(outside) <= 1


# The same editor read by OCR: the back chevron merges into
# the title ("< Add description") and there is no "Back" text; the chevron sits where the trim
# screen's X does, so it is tapped at that measured place.
DESCRIPTION_BACK = "description back (measured)"


# The Shorts editor of a restored draft, read by OCR because it plays the clip:
# "Add sound", "Swipe up to edit", "Edit", "Next" and no text for
# its back arrow ("Exit editor" in the tree), measured at (31.5, 98) on the 440 x 956 phone.
EDITOR_BACK = "editor back arrow (measured)"
EDITOR_BACK_POINT = (31.5, 98.0)


# A full-screen offer YouTube shows on launch now and then ("Welcome to YouTube Premium",
# 2026-11-15: it stopped a post). These are tried only on a screen nothing else recognises,
# and the loop still has to end on YouTube's tabs.
DISMISS_WORDS = ("No thanks", "Not now", "Maybe later", "Skip", "Dismiss", "Got it")
PROMO_CLOSE = "offer X"
CLOSE_MARKS = ("x", "X", "×", "✕", "Close")


# YouTube's tab bar became icons only (home, Shorts, +, the profile picture: captured
# 2026-11-15), so pixels show no "You" there. The Home feed is known by the chips under the
# logo ("Home", "Subs", ...), and the profile tab is tapped at its measured place: the fourth of
# four tabs, (377, 905) points on the 440 x 956 reference phone. The You page that opens is
# proven by its "Accounts" control before anything else is tapped.
YOU_TAB_POINT = (377.0, 905.0)
# The profile ("You") tab's accessibility id, read off the phone on 2026-11-15.
YOU_TAB_ID = "id.ui.pivotbar.FElibrary.button"
FEED_CHIPS = ("Subs", "Live", "Music", "Movies")


def home_feed(labels: list[str]) -> bool:
    """YouTube's Home feed by its chip row: "Home" beside at least one of its neighbours."""
    words = {word for label in labels for word in label.split()}
    return "Home" in words and any(chip in words for chip in FEED_CHIPS)


# "Add details" and "Set visibility" read by OCR: the back chevron leads the title, at x 41 on the
# details page and 19 on the pages below it, so it is tapped where the read title begins.
TITLE_BACK = "back chevron beside the title"
TITLE_BACK_X = {"Add details": 41.0}
BACK_TITLES = ("Add details", "Set visibility", "Select audience", "Add tags", "Attributes")
# What YouTube offers when an unfinished upload is closed. Only a composer this app opened is thrown
# away; anything else may be the owner's own draft, which is kept.
KEEP_DRAFT = ("Save draft", "Save as draft", "Save")
DROP_DRAFT = ("Discard", "Discard changes", "Discard draft", "Delete", "Start over")


def leftover_choice(labels: list[str]) -> str | None:
    """The answer to YouTube's "keep this unfinished upload?" question, or None when it is not asked."""
    if not any(label.casefold().startswith(("discard changes", "discard this", "discard draft", "save draft?",
                                            "save this", "save as draft?")) and label.endswith("?")
               for label in labels):
        return None
    if repair.composer_is_ours(YOUTUBE):
        offered = [word for word in DROP_DRAFT if word in labels]
    else:
        offered = [word for word in KEEP_DRAFT if word in labels]
        if not offered:
            raise repair.NeedsOwner("YouTube has an unfinished upload open that this app did not start; "
                                    "save or discard it in YouTube on the phone", look_again=True)
    return offered[0] if offered else None


def exit_target(labels: list[str]) -> str | None:
    """Return the single observed back control, or None at YouTube's tabs."""
    plain = [label.lstrip("<‹ ").strip() for label in labels]
    if choice := leftover_choice(labels):
        return choice
    if "Add description" in plain and "Back" not in labels and "Add description" not in labels:
        return DESCRIPTION_BACK
    if "Exit editor" not in labels and "Next" in labels and ("Swipe up to edit" in labels or (
            "Add sound" in labels and "Choose a part of the video" not in labels and "Exit trim" not in labels)):
        return EDITOR_BACK
    if "You" in labels or home_feed(labels):
        return None
    if "Back" not in labels and any(title in plain for title in BACK_TITLES):
        return TITLE_BACK
    if "Subscribe" in labels and "Save" in labels:
        return None  # a Shorts player left open: its tab bar (icons) is still there; the You tab is looked up by id
    if "Accounts" in labels and "Close" in labels:
        return "Close"
    if "Set visibility" in labels and "Back" in labels:
        return "Back"
    if "Add details" in labels and "Back" in labels:
        return "Back"
    # The description editor of an unfinished upload YouTube restored (recorded:
    # title "Add description", "Back" at the top left, keyboard up). Back closes it.
    if "Add description" in labels and "Back" in labels:
        return "Back"
    if "Exit editor" in labels:
        return "Exit editor"
    if "Exit trim" in labels:
        return "Exit trim"
    if "Choose a part of the video" in labels and "Next" in labels:
        return TRIM_X  # the playing trim screen read by OCR: its X is an icon OCR cannot read
    if "Collapse video" in labels:
        return "Collapse video"
    if "id.navigation.search.text_field" in labels and "Back" in labels:
        return "Back"
    for word in DISMISS_WORDS:
        if word in labels:
            return word
    if any(mark in labels for mark in CLOSE_MARKS):
        return PROMO_CLOSE
    raise ValueError("YouTube is on a screen this app does not know")


def feed_with_hidden_tabs(rows: list[dict], layout: PhoneLayout) -> bool:
    """A YouTube feed scrolled down hides the tab bar; its "All" chip stays at the top.

    Seen with the Home feed scrolled, a mini-player in the corner and no tab
    bar, so no "You" to read. A short scroll back up brings the tab bar back.
    """
    return any(row.get("text") == "All" and row.get("y", layout.height) < 0.2 * layout.height for row in rows)


def reveal_tab_bar(phone, rows: list[dict]) -> bool:
    if not any(row.get("text") == "All" for row in rows):
        return False
    layout = PhoneLayout.from_info(phone.screen_info())
    if not feed_with_hidden_tabs(rows, layout):
        return False
    # Left of center and above the corner mini-player; a downward drag scrolls the feed up.
    x = layout.width * 0.3
    phone.swipe(x, layout.height * 0.40, x, layout.height * 0.62, 0.4)
    time.sleep(1.0)
    return True


def exit_by_icon(phone) -> bool:
    """Leave a page of a restored upload whose way out is an icon without text: found by its id, or
    the thumbnail editor's X by the disc beside it."""
    from .phone import capture

    layout = PhoneLayout.from_info(phone.screen_info())
    lookup = getattr(phone, "elements_by_ids", None)
    found = list(lookup((THUMBNAIL_BACK_ID, DETAILS_BACK_ID))) if lookup is not None else []
    if len(found) == 1:
        rect = found[0]["rect"]
        phone.tap(float(rect["x"]) + float(rect["width"]) / 2, float(rect["y"]) + float(rect["height"]) / 2)
    elif thumbnail_editor(capture.pixels_png(), layout):
        phone.tap(*layout.reference_point(*THUMBNAIL_BACK_POINT))
    else:
        return False
    time.sleep(1.2)
    return True


def reopen(phone) -> None:
    """YouTube quit for real and opened again: another app, a system screen or an unknown page was up."""
    from .phone_link import upload_pending
    if not upload_pending(YOUTUBE):
        phone.close_app(YOUTUBE)
    phone.press_home()
    try:
        phone.open_app(YOUTUBE, wait_seconds=4)
    except VideoSurfaceError:
        pass


def open_tabs(phone) -> None:
    # YouTube reopens on whatever was last watched, full screen and landscape-only (2026-10-06,
    # captured): no navigation reads that and WDA cannot turn it upright. Quitting first (about
    # 1 s) opens it on Home. Never while one of this app's uploads may still be running.
    from .phone_link import upload_pending
    if not upload_pending(YOUTUBE):
        phone.close_app(YOUTUBE)
    phone.press_home()
    try:
        # Confirms the launch with activeAppInfo, unless YouTube is already playing a feed
        # preview: then the driver refuses to ask, and the tab bar read below (and the You
        # page the caller opens next) is what proves YouTube is in front.
        phone.open_app(YOUTUBE, wait_seconds=4)
    except VideoSurfaceError:
        pass
    reveals = reopened = icons = 0
    for _ in range(8):
        deadline = time.monotonic() + 12
        while True:
            rows = visible_rows(phone)
            labels = [row["text"] for row in rows]
            try:
                target = exit_target(labels)
                break
            except ValueError:
                if reveals < 2 and reveal_tab_bar(phone, rows):
                    reveals += 1
                    continue
                # On the description editor the tree can hold only the
                # keyboard; YouTube's own title and back chevron are visible only in pixels.
                try:
                    rows = pixel_rows(phone)
                    labels = [row["text"] for row in rows]
                    target = exit_target(labels)
                    break
                except ValueError:
                    pass
                if icons < 4 and exit_by_icon(phone):
                    icons += 1
                    deadline = time.monotonic() + 12
                    continue
                if time.monotonic() >= deadline:
                    if reopened:
                        raise
                    reopened, deadline = 1, time.monotonic() + 12
                    reopen(phone)
                time.sleep(0.4)
        if target is None:
            return
        if target in (TRIM_X, DESCRIPTION_BACK, EDITOR_BACK):
            point = EDITOR_BACK_POINT if target == EDITOR_BACK else TRIM_X_POINT
            phone.tap(*PhoneLayout.from_info(phone.screen_info()).reference_point(*point))
        elif target == TITLE_BACK:
            layout = PhoneLayout.from_info(phone.screen_info())
            title = [row for row in rows if row["y"] < 0.2 * layout.height
                     and row["text"].lstrip("<‹ ").strip() in BACK_TITLES]
            if len(title) != 1:
                raise ValueError("YouTube's back control is ambiguous")
            text = title[0]["text"]
            if text.startswith(("<", "‹")):
                x = title[0]["x"] - title[0]["w"] / 2 + 5
            else:
                x = layout.reference_point(TITLE_BACK_X.get(text.strip(), 19.0), 0)[0]
            phone.tap(x, title[0]["y"])
        elif target == PROMO_CLOSE:
            # The offer's X sits in a top corner; an "x" anywhere else is not it.
            height = PhoneLayout.from_info(phone.screen_info()).height
            marks = [row for row in rows if row["text"] in CLOSE_MARKS and row.get("y", height) < 0.2 * height]
            if len(marks) != 1 and not reopened:
                # An "X" read elsewhere is no offer: a Home Screen with the X app's icon, for one.
                reopened = 1
                reopen(phone)
                continue
            if len(marks) != 1:
                raise ValueError("YouTube shows an offer this app cannot close; close it on the phone once")
            phone.tap(marks[0]["x"], marks[0]["y"])
        else:
            matches = [row for row in rows if row["text"] == target]
            if len(matches) != 1:
                raise ValueError(f"YouTube {target!r} control is ambiguous")
            phone.tap(matches[0]["x"], matches[0]["y"])
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            next_labels = [row["text"] for row in visible_rows(phone)]
            try:
                next_target = exit_target(next_labels)
            except ValueError:
                # An unrecognised screen is still a changed one (19:51: Discard led to the
                # editor, read only by OCR); the outer loop reads it again, OCR included.
                if next_labels != labels:
                    break
                time.sleep(0.4)
                continue
            if next_target is None or next_target != target or next_labels != labels:
                break
            time.sleep(0.4)
        else:
            raise ValueError(f"YouTube {target!r} did not change the screen")
    raise ValueError("YouTube did not return to its main tabs")
