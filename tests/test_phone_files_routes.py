"""The loopback routes for the iPhone view: clip list, copy, add to queue, and the LocalSend switch."""

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from video_drop import localsend, phone_files, phone_library, server
from video_drop.core import Store


class PhoneFilesRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name) / "state"
        self.state.mkdir()
        self.folder = Path(self.temp.name) / "From iPhone"
        self.folder.mkdir()
        self.busy = None
        self.copies = phone_files.Copies(self.state / "copies.json")
        self.receiver = localsend.Receiver(self.folder, port=0, bind="127.0.0.1", multicast=False)
        library = phone_library.Library(self.state, lambda: None, self.copies, lambda: self.busy)
        self.patches = [patch.object(server, "STATE", self.state), patch.object(phone_files, "DESTINATION", self.folder),
                        patch.object(server, "PHONE_COPIES", self.copies), patch.object(server, "PHONE_LIBRARY", library),
                        patch.object(server, "LOCALSEND", self.receiver), patch.object(server, "complete_video", lambda p: True),
                        patch.object(server, "auto_analysis", lambda release_id: None)]
        for item in self.patches:
            item.start()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.receiver.stop()
        for item in self.patches:
            item.stop()
        self.temp.cleanup()

    def call(self, path, body=None):
        url = f"http://127.0.0.1:{self.http.server_port}{path}"
        request = Request(url, data=json.dumps(body).encode(), method="POST") if body is not None else Request(url)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.loads(error.read()) if error.headers.get_content_type() == "application/json" else {}

    def test_list_reports_cached_clips_and_which_are_on_the_pc(self):
        local = self.folder / "IMG_1.MOV"
        local.write_bytes(b"clip")
        self.copies.add("/DCIM/100APPLE/IMG_1.MOV", local)
        entries = [{"path": "/DCIM/100APPLE/IMG_1.MOV", "name": "IMG_1.MOV", "kind": "video", "source": "camera roll"},
                   {"path": "/DCIM/100APPLE/IMG_2.MOV", "name": "IMG_2.MOV", "kind": "video", "source": "camera roll"}]
        (self.state / "phone-library").mkdir()
        (self.state / "phone-library" / "listing.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")
        status, body = self.call("/api/phone-files")
        self.assertEqual(status, 200)
        self.assertEqual([(e["name"], e["onPc"]) for e in body["entries"]], [("IMG_1.MOV", True), ("IMG_2.MOV", False)])
        self.assertEqual(body["pull"]["running"], False)

    def test_copy_and_refresh_refuse_while_the_phone_is_busy_or_the_path_is_wrong(self):
        self.busy = "a post"
        status, body = self.call("/api/phone-files/refresh", {})
        self.assertEqual(status, 400)
        self.assertIn("busy with a post", body["error"])
        self.assertEqual(self.call("/api/phone-files/pull", {"paths": ["/DCIM/../x"]})[0], 400)
        self.assertEqual(self.call("/api/phone-files/thumb?path=/etc/passwd")[0], 404)

    def test_add_to_queue_takes_only_files_from_the_from_iphone_folder(self):
        clip = self.folder / "clip.mp4"
        clip.write_bytes(b"finished video")
        outside = Path(self.temp.name) / "other.mp4"
        outside.write_bytes(b"finished video")
        self.assertEqual(self.call("/api/phone-files/add-to-queue", {"path": str(outside)})[0], 400)
        self.assertEqual(self.call("/api/phone-files/add-to-queue", {"path": str(self.folder / ".." / "other.mp4")})[0], 400)
        status, body = self.call("/api/phone-files/add-to-queue", {"path": str(clip)})
        self.assertEqual((status, body["release"]["source_name"]), (201, "clip.mp4"))
        with Store(self.state / "video-drop.sqlite") as store:
            self.assertEqual(len(store.drafts()), 1)

    def test_localsend_switch_listens_only_while_on_and_remembers_the_setting(self):
        self.assertEqual(self.call("/api/localsend")[1]["enabled"], False)
        self.assertFalse(self.call("/api/localsend")[1]["listening"])
        status, body = self.call("/api/localsend/toggle", {"enabled": True})
        self.assertEqual((status, body["enabled"], body["listening"]), (200, True, True))
        self.assertEqual(self.call("/api/localsend")[1]["enabled"], True)
        body = self.call("/api/localsend/toggle", {"enabled": False})[1]
        self.assertEqual((body["enabled"], body["listening"]), (False, False))
        self.assertEqual(self.call("/api/localsend/toggle", {"enabled": "yes"})[0], 400)
        self.assertEqual(self.call("/api/localsend/decide", {"sessionId": "gone", "accept": True})[0], 400)


if __name__ == "__main__":
    unittest.main()
