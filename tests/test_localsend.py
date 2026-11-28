"""The LocalSend receiver on 127.0.0.1 with an ephemeral port: no multicast, no phone."""

import hashlib
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from video_drop import localsend
from video_drop.localsend import Receiver, is_private_address

SENDER = {"alias": "Mark's iPhone", "version": "2.1", "deviceModel": "iPhone", "deviceType": "mobile",
          "fingerprint": "abc", "port": 53317, "protocol": "https", "download": False}


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "From iPhone"
        self.private = lambda ip: ip == "127.0.0.1"
        self.free = 10 * 1024 ** 3
        self.receiver = Receiver(self.folder, port=0, bind="127.0.0.1", multicast=False, decision_seconds=5,
                                 is_private=lambda ip: self.private(ip), free=lambda folder: self.free)
        self.receiver.start()

    def tearDown(self):
        self.receiver.stop()
        self.temp.cleanup()

    def call(self, method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.receiver.port, timeout=10)
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers=headers or {})
        response = conn.getresponse()
        text = response.read()
        conn.close()
        return response.status, (json.loads(text) if text else None)

    def prepare(self, files, decide=True):
        """POST prepare-upload, answer the owner's prompt from here, and return (status, body)."""
        result = {}
        body = {"info": SENDER, "files": files}
        thread = threading.Thread(target=lambda: result.update(
            zip(("status", "body"), self.call("POST", f"{localsend.API}/prepare-upload", body))))
        thread.start()
        if decide is not None:
            deadline = time.time() + 5
            while not self.receiver.status()["pending"] and time.time() < deadline:
                time.sleep(0.01)
            self.receiver.decide(self.receiver.status()["pending"]["sessionId"], decide)
        thread.join(10)
        return result["status"], result["body"]

    def accepted(self, payload=b"video bytes"):
        files = {"f1": {"id": "f1", "fileName": "../clip.mov", "size": len(payload), "fileType": "video/quicktime",
                        "sha256": hashlib.sha256(payload).hexdigest()}}
        status, body = self.prepare(files)
        self.assertEqual(status, 200)
        return body["sessionId"], body["files"]["f1"]

    def upload(self, session, token, payload, declared=None):
        path = f"{localsend.API}/upload?sessionId={session}&fileId=f1&token={token}"
        return self.call("POST", path, raw=payload,
                         headers={"Content-Length": str(len(payload) if declared is None else declared)})

    def test_register_and_info_answer_with_our_identity(self):
        status, body = self.call("POST", f"{localsend.API}/register", SENDER)
        self.assertEqual((status, body["alias"], body["deviceType"], body["download"]),
                         (200, "Auto iPhone Uploader", "desktop", False))
        self.assertEqual(self.call("GET", f"{localsend.API}/info")[1], body)

    def test_accept_and_upload_saves_the_file_under_a_safe_name(self):
        session, token = self.accepted()
        self.assertEqual(self.upload(session, token, b"video bytes")[0], 200)
        self.assertEqual((self.folder / "clip.mov").read_bytes(), b"video bytes")
        self.assertEqual(list(self.folder.glob("*.part")), [])
        self.assertEqual(self.receiver.status()["recent"][0]["name"], "clip.mov")
        self.assertIsNone(self.receiver.status()["session"])
        session, token = self.accepted()
        self.upload(session, token, b"video bytes")
        self.assertTrue((self.folder / "clip (2).mov").is_file())

    def test_decline_and_timeout_answer_403(self):
        files = {"f1": {"id": "f1", "fileName": "a.mov", "size": 3}}
        self.assertEqual(self.prepare(files, decide=False)[0], 403)
        self.receiver.decision_seconds = 0.1
        self.assertEqual(self.prepare(files, decide=None)[0], 403)
        self.assertIsNone(self.receiver.status()["pending"])

    def test_wrong_token_and_wrong_ip_are_403(self):
        session, token = self.accepted()
        self.assertEqual(self.upload(session, token + "x", b"video bytes")[0], 403)
        self.assertEqual(self.upload("other", token, b"video bytes")[0], 403)
        with self.assertRaises(localsend.Refusal) as caught:
            self.receiver.upload("192.168.1.9", {"sessionId": [session], "fileId": ["f1"], "token": [token]},
                                 11, lambda n: b"")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.call("POST", f"{localsend.API}/upload?sessionId={session}")[0], 400)

    def test_size_mismatch_is_400_and_leaves_nothing(self):
        session, token = self.accepted()
        self.assertEqual(self.upload(session, token, b"video bytes!!", declared=13)[0], 400)
        self.assertEqual(list(self.folder.iterdir()) if self.folder.exists() else [], [])

    def test_short_upload_is_refused_and_cleaned_up(self):
        session, token = self.accepted()
        conn = http.client.HTTPConnection("127.0.0.1", self.receiver.port, timeout=10)
        conn.putrequest("POST", f"{localsend.API}/upload?sessionId={session}&fileId=f1&token={token}")
        conn.putheader("Content-Length", "11")
        conn.endheaders(b"video")
        conn.sock.shutdown(1)
        self.assertEqual(conn.getresponse().status, 400)
        conn.close()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_checksum_mismatch_is_422_and_deleted(self):
        files = {"f1": {"id": "f1", "fileName": "a.mov", "size": 5, "sha256": "0" * 64}}
        status, body = self.prepare(files)
        self.assertEqual(self.upload(body["sessionId"], body["files"]["f1"], b"hello")[0], 422)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_second_session_is_409_until_the_first_ends(self):
        session, token = self.accepted()
        files = {"f9": {"id": "f9", "fileName": "b.mov", "size": 1}}
        self.assertEqual(self.prepare(files, decide=None)[0], 409)
        self.assertEqual(self.call("POST", f"{localsend.API}/cancel?sessionId={session}")[0], 200)
        self.assertEqual(self.upload(session, token, b"video bytes")[0], 403)
        self.assertEqual(self.prepare(files)[0], 200)

    def test_non_private_address_is_403_everywhere(self):
        self.private = lambda ip: False
        self.assertEqual(self.call("GET", f"{localsend.API}/info")[0], 403)
        self.assertEqual(self.call("POST", f"{localsend.API}/register", SENDER)[0], 403)
        self.assertEqual(self.call("POST", f"{localsend.API}/prepare-upload", {"info": {}, "files": {}})[0], 403)

    def test_bad_bodies_empty_lists_full_disk_and_rate_limit(self):
        prepare = f"{localsend.API}/prepare-upload"
        self.assertEqual(self.call("POST", prepare, {"info": {}})[0], 400)
        self.assertEqual(self.call("POST", prepare, {"info": {}, "files": {"a": {"size": -1}}})[0], 400)
        self.assertEqual(self.call("POST", prepare, {"info": {}, "files": {}})[0], 204)
        self.free = 1024 ** 3 + 5
        self.assertEqual(self.prepare({"f": {"id": "f", "fileName": "a.mov", "size": 6}}, decide=None)[0], 403)
        self.free = 10 * 1024 ** 3
        while self.call("POST", prepare, {"info": {}, "files": {}})[0] != 429:
            pass
        self.assertEqual(len(self.receiver.attempts["127.0.0.1"]), localsend.PREPARES_PER_MINUTE)

    def test_stopping_closes_the_port(self):
        port = self.receiver.port
        self.receiver.stop()
        with self.assertRaises(OSError):
            http.client.HTTPConnection("127.0.0.1", port, timeout=2).request("GET", "/")


class AddressTests(unittest.TestCase):
    def test_private_ranges_only(self):
        for ip in ("10.1.2.3", "172.16.0.1", "172.31.255.1", "192.168.1.20", "169.254.3.4", "fd00::1", "fe80::1%12",
                   "::ffff:192.168.0.2"):
            self.assertTrue(is_private_address(ip), ip)
        for ip in ("8.8.8.8", "172.32.0.1", "127.0.0.1", "2001:db8::1", "not an ip", "0.0.0.0"):
            self.assertFalse(is_private_address(ip), ip)


if __name__ == "__main__":
    unittest.main()
