import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from scripts import phone_youtube as yt
from video_drop import failure_capture, server, taught_taps
from video_drop.phone_ui import PhoneLayout


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_record_lookup_and_forget_use_one_key(self):
        entry = taught_taps.record(self.state, "YouTube", "details", "Next", 0.5, 0.25)
        self.assertEqual(taught_taps.key("YouTube", "details", "Next"), "YouTube/details/Next")
        self.assertEqual(taught_taps.lookup(self.state, "YouTube", "details", "Next")["x"], entry["x"])
        self.assertIsNone(taught_taps.lookup(self.state, "YouTube", "other", "Next"))
        self.assertTrue(taught_taps.forget(self.state, "YouTube", "details", "Next"))
        self.assertFalse(taught_taps.forget(self.state, "YouTube", "details", "Next"))

    def test_bad_values_are_refused(self):
        for args in [("YouTube", "s", "Next", 1.2, 0.5), ("YouTube", "s", "Next", -0.1, 0.5), ("YouTube", "s", "Next", True, 0.5),
                     ("YouTube", "s", "Next", "0.5", 0.5), ("", "s", "Next", 0.5, 0.5), ("YouTube", "s", "", 0.5, 0.5),
                     ("YouTube", "s", "a\nb", 0.5, 0.5), ("YouTube", "s", "x" * 500, 0.5, 0.5), (None, "s", "Next", 0.5, 0.5)]:
            with self.assertRaises(taught_taps.TaughtTapError, msg=args):
                taught_taps.record(self.state, *args)

    def test_file_size_is_capped(self):
        with patch.object(taught_taps, "MAX_ENTRIES", 2):
            taught_taps.record(self.state, "YouTube", "s", "A", 0.1, 0.1)
            taught_taps.record(self.state, "YouTube", "s", "B", 0.1, 0.1)
            with self.assertRaises(taught_taps.TaughtTapError):
                taught_taps.record(self.state, "YouTube", "s", "C", 0.1, 0.1)
            taught_taps.record(self.state, "YouTube", "s", "A", 0.2, 0.2)  # replacing one still works
        with patch.object(taught_taps, "MAX_BYTES", 50), self.assertRaises(taught_taps.TaughtTapError):
            taught_taps.record(self.state, "YouTube", "s", "D", 0.1, 0.1)

    def test_final_tap_labels_are_refused_and_never_found(self):
        for label in ("Upload Short", "share", "Schedule", "Post", "Post now"):
            with self.assertRaisesRegex(taught_taps.TaughtTapError, "Tap it yourself"):
                taught_taps.record(self.state, "YouTube", "s", label, 0.5, 0.5)
        (self.state / taught_taps.FILE).write_text(json.dumps(
            {"YouTube/s/Post": {"flow": "YouTube", "stage": "s", "label": "Post", "x": 0.5, "y": 0.5}}), encoding="utf-8")
        self.assertIsNone(taught_taps.lookup(self.state, "YouTube", "s", "Post"))

    def test_screenshot_path_stays_inside_failures(self):
        folder = self.state / "failures" / "YouTube-1"
        folder.mkdir(parents=True)
        (folder / "screen.png").write_bytes(b"png")
        (self.state / "secret" / "x").mkdir(parents=True)
        (self.state / "secret" / "x" / "screen.png").write_bytes(b"no")
        self.assertEqual(taught_taps.failure_screen(self.state, "YouTube-1"), (folder / "screen.png").resolve())
        for bad in ("..", "../secret/x", "..\\secret", "YouTube-1/..", "", ".hidden", "nope"):
            self.assertIsNone(taught_taps.failure_screen(self.state, bad), bad)

    def test_capture_writes_missing_json_that_latest_failure_reads(self):
        error = yt.PhoneUploadError("Expected 'Next'", taught_taps.missing_control("YouTube", "details", "Next", {"width": 440, "height": 956}))
        with patch("video_drop.phone.capture.pixels_png", return_value=b"png"), patch("video_drop.ocr.read_png", return_value=[]):
            folder = failure_capture.capture(self.state, "YouTube", error)
        self.assertEqual(json.loads((folder / "missing.json").read_text())["label"], "Next")
        latest = taught_taps.latest_failure(self.state)
        self.assertEqual((latest["flow"], latest["stage"], latest["label"], latest["final"]), ("YouTube", "details", "Next", False))
        self.assertEqual(latest["image"], f"/api/failures/{folder.name}/screen.png")


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = Path(self.dir.name)
        self.patch = patch.object(server, "STATE", self.state)
        self.patch.start()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.http.server_port}"

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.patch.stop()
        self.dir.cleanup()

    def post(self, body):
        request = Request(self.base + "/api/taught-taps", data=json.dumps(body).encode(), method="POST",
                          headers={"Content-Type": "application/json"})
        with urlopen(request) as response:
            return response.status, json.load(response)

    def test_teach_list_and_forget(self):
        spot = {"flow": "YouTube", "stage": "details", "label": "Next", "x": 0.4, "y": 0.9}
        self.assertEqual(self.post(spot)[0], 201)
        with urlopen(self.base + "/api/taught-taps") as response:
            self.assertEqual(json.load(response)["taps"][0]["label"], "Next")
        self.assertTrue(self.post({**spot, "x": None, "y": None})[1]["removed"])
        with urlopen(self.base + "/api/taught-taps") as response:
            self.assertEqual(json.load(response)["taps"], [])

    def test_bad_and_final_spots_get_a_plain_400(self):
        for body in ({"flow": "YouTube", "stage": "s", "label": "Next", "x": 3, "y": 0.1},
                     {"flow": "YouTube", "stage": "s", "label": "Upload Short", "x": 0.1, "y": 0.1}):
            with self.assertRaises(HTTPError) as caught:
                self.post(body)
            self.assertEqual(caught.exception.code, 400)
            self.assertTrue(json.load(caught.exception)["error"])

    def test_latest_failure_and_screenshot(self):
        with urlopen(self.base + "/api/failures/latest") as response:
            self.assertIsNone(json.load(response)["failure"])
        older = self.state / "failures" / "YouTube-20260101-000000"
        newer = self.state / "failures" / "YouTube-20260102-000000"
        for folder, label in ((older, "Old"), (newer, "Next")):
            folder.mkdir(parents=True)
            (folder / "screen.png").write_bytes(b"\x89PNG" + label.encode())
            (folder / "missing.json").write_text(json.dumps({"flow": "YouTube", "stage": "s", "label": label}))
        with urlopen(self.base + "/api/failures/latest") as response:
            failure = json.load(response)["failure"]
        self.assertEqual(failure["label"], "Next")
        with urlopen(self.base + failure["image"]) as response:
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertTrue(response.read().endswith(b"Next"))
        for bad in ("/api/failures/..%2Fx/screen.png", "/api/failures/nope/screen.png", "/api/failures/%2e%2e/screen.png"):
            with self.assertRaises(HTTPError, msg=bad) as caught:
                urlopen(self.base + bad)
            self.assertEqual(caught.exception.code, 404)


class TapFallbackTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = Path(self.dir.name)
        self.phone = MagicMock()
        patches = [patch.object(yt, "phone", self.phone), patch.object(yt, "layout", return_value=PhoneLayout(400, 800)),
                   patch.object(yt.time, "sleep"), patch.dict(failure_capture.CURRENT, {"state": self.state, "flow": "YouTube"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)
        taught_taps.STAGE = "details"
        self.addCleanup(setattr, taught_taps, "STAGE", "")

    def rows(self, *texts):
        return [{"text": t, "x": 10, "y": 20} for t in texts]

    def test_found_label_ignores_taught_spot(self):
        taught_taps.record(self.state, "YouTube", "details", "Next", 0.5, 0.5)
        with patch.object(yt, "screen", return_value=self.rows("Next")):
            yt.tap("Next", timeout=1)
        self.phone.tap.assert_called_once_with(10, 20)

    def test_missing_label_taps_scaled_spot(self):
        taught_taps.record(self.state, "YouTube", "details", "Next", 0.5, 0.25)
        with patch.object(yt, "screen", return_value=self.rows("Other")), patch.object(yt.time, "monotonic", side_effect=[0, 5]):
            yt.tap("Next", timeout=1)
        self.phone.tap.assert_called_once_with(200.0, 200.0)

    def test_missing_label_without_a_spot_still_stops_with_a_key(self):
        with patch.object(yt, "screen", return_value=self.rows("Other")), patch.object(yt.time, "monotonic", side_effect=[0, 5]):
            with self.assertRaises(yt.PhoneUploadError) as caught:
                yt.tap("Next", timeout=1)
        self.assertEqual(caught.exception.missing, {"flow": "YouTube", "stage": "details", "label": "Next",
                                                    "screen": {"width": 400, "height": 800}})
        self.phone.tap.assert_not_called()

    def test_final_label_never_uses_a_spot(self):
        (self.state / taught_taps.FILE).write_text(json.dumps(
            {"YouTube/details/Upload Short": {"flow": "YouTube", "stage": "details", "label": "Upload Short", "x": 0.5, "y": 0.5}}))
        with patch.object(yt, "screen", return_value=self.rows("Other")), patch.object(yt.time, "monotonic", side_effect=[0, 5]):
            with self.assertRaises(yt.PhoneUploadError):
                yt.tap("Upload Short", timeout=1)
        self.phone.tap.assert_not_called()


class PageTests(unittest.TestCase):
    def test_teach_and_settings_markup_are_in_the_page(self):
        page = (server.ROOT / "web" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="teachTap"', "Show the app where to tap", 'id="teachShot"', 'id="teachSave"', "Save this spot",
                       'id="teachCancel"', "It was looking for: ", "/api/failures/latest", "/api/taught-taps",
                       'id="tapGroup"', 'id="tapList"', "Saved tap spots", "Remove"):
            self.assertIn(needle, page)
