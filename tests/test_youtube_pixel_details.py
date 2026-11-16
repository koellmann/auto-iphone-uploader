"""YouTube's details screen is read from pixels and exact-id lookups, never a whole-screen tree."""

import unittest
from unittest.mock import MagicMock, patch

from scripts import phone_youtube as yt
from video_drop.phone_ui import PhoneLayout, first_frame_point

LAYOUT = PhoneLayout(440, 956)


class NormalisedRowTests(unittest.TestCase):
    def test_arrows_are_stripped_and_kept_aside(self):
        row = yt.normalised_row({"text": "< Add details", "x": 1, "y": 2})
        self.assertEqual((row["text"], row["ocrText"]), ("Add details", "< Add details"))
        self.assertEqual(yt.normalised_row({"text": "‹ Back"})["text"], "Back")
        self.assertEqual(yt.normalised_row({"text": "Accounts v"})["text"], "Accounts")
        self.assertEqual(yt.normalised_row({"text": "Visibility >"})["text"], "Visibility")
        self.assertEqual(yt.normalised_row({"text": "Visibility ›"})["text"], "Visibility")

    def test_plain_text_is_untouched(self):
        row = {"text": "Caption your Short", "x": 1, "y": 2}
        self.assertIs(yt.normalised_row(row), row)
        self.assertEqual(yt.normalised_row({"text": "Move"})["text"], "Move")
        self.assertEqual(yt.normalised_row({"text": "<3 fans"})["text"], "<3 fans")


class DetailsReadTests(unittest.TestCase):
    def test_handle_must_be_single(self):
        rows = [{"text": "Mark, @DeutschMark", "y": 200}, {"text": "Title", "y": 300}]
        self.assertEqual(yt.details_handle(rows), "@deutschmark")
        with self.assertRaises(yt.PhoneUploadError):
            yt.details_handle([{"text": "Title"}])
        with self.assertRaises(yt.PhoneUploadError):
            yt.details_handle([{"text": "@a"}, {"text": "@b"}])

    def test_title_match_is_lenient_but_not_blind(self):
        title = "My Long Short Title About Things"
        self.assertTrue(yt.title_shown(title, [{"text": "my long shor"}, {"text": "x"}]))
        self.assertTrue(yt.title_shown(title, [{"text": "MY LONG SHORT TITLE ABOUT"}]))
        self.assertFalse(yt.title_shown(title, [{"text": "Caption your Short"}]))

    def test_frame_by_id_builds_the_tap_point_from_the_rect(self):
        phone = MagicMock()
        phone.elements_by_ids.return_value = [{"rect": {"x": 20, "y": 700, "width": 400, "height": 60}}]
        with patch.object(yt, "phone", phone), patch.object(yt, "layout", lambda: LAYOUT):
            frame = yt.frame_by_id("Thumbnail frame selector")
            self.assertEqual(first_frame_point(frame), (25.0, 730.0))
            phone.tap.reset_mock()
            yt.tap_id("Thumbnail frame selector")
            phone.tap.assert_called_once_with(220.0, 730.0)
        phone.ui_tree.assert_not_called()

    def test_missing_or_offscreen_id_is_none(self):
        phone = MagicMock()
        with patch.object(yt, "phone", phone), patch.object(yt, "layout", lambda: LAYOUT):
            phone.elements_by_ids.return_value = []
            self.assertIsNone(yt.frame_by_id("x"))
            phone.elements_by_ids.return_value = [{"rect": {"x": 20, "y": 2000, "width": 10, "height": 10}}]
            self.assertIsNone(yt.frame_by_id("x"))
            with self.assertRaises(yt.PhoneUploadError):
                yt.tap_id("x")


class DescriptionPixelTests(unittest.TestCase):
    def test_editor_open_and_typing_never_read_the_tree(self):
        phone = MagicMock()
        phone.first_value.return_value = "line one\nline two"
        phone.elements_by_ids.return_value = [{"rect": {"x": 300, "y": 500, "width": 100, "height": 40}}]
        with patch.object(yt, "phone", phone), patch.object(yt, "layout", lambda: LAYOUT), \
                patch.object(yt, "pixels_only", lambda: True), patch.object(yt.time, "sleep"):
            self.assertTrue(yt.description_editor_open())
            yt.type_description("line one\nline two")
        phone.ui_tree.assert_not_called()
        self.assertEqual([c.args[0] for c in phone.type_text.call_args_list], ["line one", "line two"])
        phone.tap.assert_called_once_with(350.0, 520.0)

    def test_wrong_text_stops(self):
        phone = MagicMock()
        phone.first_value.return_value = "other"
        with patch.object(yt, "phone", phone), patch.object(yt, "pixels_only", lambda: True), \
                patch.object(yt.time, "sleep"):
            with self.assertRaises(yt.PhoneUploadError):
                yt.type_description("line one")


if __name__ == "__main__":
    unittest.main()
