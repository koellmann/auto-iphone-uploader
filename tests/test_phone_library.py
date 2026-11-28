"""The cached phone library: Photos database metadata, new-clip marks and thumbnails, with a fake go-ios."""

import json
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from video_drop import phone_library
from video_drop.phone_files import Copies, Phone
from video_drop.phone_library import Library, merge_assets, read_assets

APPLE_2024 = 725846400  # 2024-01-02 00:00:00 UTC in Core Data seconds


def make_database(path: Path, columns=("ZFILENAME", "ZDIRECTORY", "ZDATECREATED", "ZDURATION", "ZKIND", "ZWIDTH",
                                       "ZHEIGHT", "ZTRASHEDSTATE", "ZHIDDEN")) -> bytes:
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE ZASSET ({', '.join(c + (' TEXT' if c in ('ZFILENAME', 'ZDIRECTORY') else ' REAL') for c in columns)})")
    rows = [("IMG_0001.MOV", "DCIM/100APPLE", APPLE_2024, 12.34, 1, 3840, 2160, 0, 0),
            ("IMG_0002.MOV", "DCIM/100APPLE", APPLE_2024 + 60, 5.0, 1, 1920, 1080, 1, 0),
            ("IMG_1001.MOV", "DCIM/101APPLE", APPLE_2024 + 3600, 30.0, 1, 1920, 1080, 0, 0)]
    wanted = ("ZFILENAME", "ZDIRECTORY", "ZDATECREATED", "ZDURATION", "ZKIND", "ZWIDTH", "ZHEIGHT",
              "ZTRASHEDSTATE", "ZHIDDEN")
    for row in rows:
        values = [v for name, v in zip(wanted, row) if name in columns]
        con.execute(f"INSERT INTO ZASSET VALUES ({','.join('?' * len(values))})", values)
    con.commit()
    con.close()
    return path.read_bytes()


class ReadAssetsTests(unittest.TestCase):
    def test_reads_dates_skips_trashed_and_survives_missing_columns(self):
        with tempfile.TemporaryDirectory() as temp:
            full = Path(temp) / "full.sqlite"
            make_database(full)
            assets = read_assets(full)
            self.assertEqual(assets[("100APPLE", "IMG_0001.MOV")]["created"], APPLE_2024 + 978307200)
            self.assertEqual(assets[("100APPLE", "IMG_0001.MOV")]["duration"], 12.3)
            self.assertTrue(assets[("100APPLE", "IMG_0002.MOV")]["skip"])
            bare = Path(temp) / "bare.sqlite"
            make_database(bare, columns=("ZFILENAME", "ZDATECREATED"))
            self.assertIsNone(read_assets(bare)[("", "IMG_0001.MOV")]["width"])
            broken = Path(temp) / "broken.sqlite"
            make_database(broken, columns=("ZDATECREATED",))
            with self.assertRaises(ValueError):
                read_assets(broken)

    def test_merge_orders_by_date_and_drops_trashed(self):
        entries = [{"path": f"/DCIM/{d}/{n}", "name": n, "kind": "video", "source": "camera roll"}
                   for d, n in (("100APPLE", "IMG_0001.MOV"), ("100APPLE", "IMG_0002.MOV"), ("101APPLE", "IMG_1001.MOV"))]
        with tempfile.TemporaryDirectory() as temp:
            make_database(Path(temp) / "p.sqlite")
            merged = merge_assets(entries, read_assets(Path(temp) / "p.sqlite"))
        self.assertEqual([e["name"] for e in merged], ["IMG_1001.MOV", "IMG_0001.MOV"])


class FakeIos:
    def __init__(self, database: bytes, thumbs=True, listing_extra=()):
        self.database, self.thumbs, self.calls, self.extra = database, thumbs, [], list(listing_extra)

    def __call__(self, args, timeout):
        self.calls.append(args)
        verb = args[2]
        path = next((a.split("=", 1)[1] for a in args if a.startswith("--path=")), "")
        if verb == "tree":
            if path == "/DCIM":
                return subprocess.CompletedProcess(args, 0, "|-100APPLE/\n|-101APPLE/\n", "")
            if path == "/DCIM/100APPLE":
                return subprocess.CompletedProcess(args, 0, "|-IMG_0001.MOV\n|-IMG_0002.MOV\n", "")
            if path == "/DCIM/101APPLE":
                return subprocess.CompletedProcess(args, 0, "".join(f"|-{n}\n" for n in ["IMG_1001.MOV", *self.extra]), "")
            if path.startswith("/PhotoData/Thumbnails") and self.thumbs:
                return subprocess.CompletedProcess(args, 0, "|-5001.JPG\n|-5005.JPG\n|-meta.plist\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")
        if verb == "pull":
            source = next(a for a in args if a.startswith("--srcPath=")).split("=", 1)[1]
            dst = Path(next(a for a in args if a.startswith("--dstPath=")).split("=", 1)[1])
            if source.endswith("-wal") or source.endswith("-shm"):
                return subprocess.CompletedProcess(args, 0, '{"level":"ERROR","msg":"no file"}', "")
            dst.write_bytes(self.database if source.endswith("Photos.sqlite") else b"x" * (900 if "5005" in source else 100))
        return subprocess.CompletedProcess(args, 0, "", "")


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name)
        self.database = make_database(self.state / "source.sqlite")
        self.busy_reason = None
        self.ios = FakeIos(self.database)
        self.library = self.make(self.ios)

    def make(self, ios):
        return Library(self.state, lambda: Phone("ios", None, run=ios), Copies(self.state / "copies.json"),
                       lambda: self.busy_reason)

    def tearDown(self):
        self.temp.cleanup()

    def refresh(self, library=None):
        library = library or self.library
        library.refresh()
        deadline = time.time() + 10
        while library.snapshot()["refreshing"] and time.time() < deadline:
            time.sleep(0.02)
        return library.snapshot()

    def test_refresh_lists_newest_first_with_dates_and_caches(self):
        snapshot = self.refresh()
        self.assertEqual(snapshot["error"], "")
        self.assertEqual([e["name"] for e in snapshot["entries"]], ["IMG_1001.MOV", "IMG_0001.MOV"])
        self.assertEqual(snapshot["entries"][1]["width"], 3840)
        self.assertEqual(snapshot["newCount"], 0)  # the first reading marks nothing new
        pulls = sum(1 for a in self.ios.calls if a[2] == "pull")
        self.refresh()
        self.assertEqual(sum(1 for a in self.ios.calls if a[2] == "pull"), pulls)  # same names: database not pulled again

    def test_new_clips_are_marked_until_seen(self):
        self.refresh()
        newer = FakeIos(self.database, listing_extra=["IMG_1002.MOV"])
        snapshot = self.refresh(self.make(newer))
        self.assertEqual(snapshot["newCount"], 1)
        self.assertTrue(next(e for e in snapshot["entries"] if e["name"] == "IMG_1002.MOV")["isNew"])
        self.assertTrue(next(e for e in snapshot["entries"] if e["name"] == "IMG_1002.MOV")["created"] is None)
        self.library.mark_seen()
        self.assertEqual(self.library.snapshot()["newCount"], 0)

    def test_bad_database_falls_back_to_names(self):
        library = self.make(FakeIos(b"not a database"))
        snapshot = self.refresh(library)
        self.assertEqual(snapshot["error"], "")
        self.assertEqual([e["name"] for e in snapshot["entries"]][:2], ["IMG_1001.MOV", "IMG_0002.MOV"])
        self.assertIsNone(snapshot["entries"][0]["created"])

    def test_refresh_refuses_while_the_phone_is_busy(self):
        self.busy_reason = "a post"
        with self.assertRaisesRegex(ValueError, "busy with a post"):
            self.library.refresh()

    def test_thumbnail_from_the_phone_keeps_the_largest_and_is_cached(self):
        self.refresh()
        path = "/DCIM/101APPLE/IMG_1001.MOV"
        thumb = self.library.thumbnail(path)
        self.assertEqual(thumb.stat().st_size, 900)
        pulls = sum(1 for a in self.ios.calls if a[2] == "pull")
        self.assertEqual(self.library.thumbnail(path), thumb)
        self.assertEqual(sum(1 for a in self.ios.calls if a[2] == "pull"), pulls)

    def test_thumbnail_missing_on_the_phone_is_remembered_and_unlisted_paths_are_refused(self):
        ios = FakeIos(self.database, thumbs=False)
        library = self.make(ios)
        self.refresh(library)
        path = "/DCIM/101APPLE/IMG_1001.MOV"
        self.assertIsNone(library.thumbnail(path))
        calls = len(ios.calls)
        self.assertIsNone(library.thumbnail(path))
        self.assertIsNone(library.thumbnail("/DCIM/999APPLE/IMG_9.MOV"))
        self.assertEqual(len(ios.calls), calls)

    def test_copied_clip_uses_ffmpeg_before_the_phone(self):
        self.refresh()
        local = self.state / "IMG_1001.MOV"
        local.write_bytes(b"clip")
        self.library.copies.add("/DCIM/101APPLE/IMG_1001.MOV", local)

        def fake_make(source, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"jpg")
            return True

        before = len(self.ios.calls)
        with mock.patch.object(Library, "_from_local", side_effect=fake_make):
            thumb = self.library.thumbnail("/DCIM/101APPLE/IMG_1001.MOV")
        self.assertEqual(thumb.read_bytes(), b"jpg")
        self.assertEqual(len(self.ios.calls), before)
        snapshot = self.library.snapshot()
        self.assertTrue(next(e for e in snapshot["entries"] if e["name"] == "IMG_1001.MOV")["onPc"])


if __name__ == "__main__":
    unittest.main()
