"""Listing and copying phone files with a fake go-ios (no phone)."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from video_drop import phone_files
from video_drop.phone_files import Copies, Phone, PullJob, parse_tree_paths, safe_filename, unique_path

FLAT_ROOT = "|-100APPLE/\n|-101APPLE/\n"
FLAT_100 = "|-IMG_0001.MOV\n|-IMG_0002.HEIC\n|-IMG_0002.AAE\n"
FLAT_101 = "|-IMG_1001.MOV\n"
NESTED = ('{"level":"info","msg":"x"}\n|-100APPLE/\n| |-IMG_0001.MOV\n| |-IMG_0002.HEIC\n'
          '|-101APPLE/\n| |-IMG_1001.MOV\n| |-sub/\n| | |-deep.MP4\n|-notes.txt\n')


class TreeParserTests(unittest.TestCase):
    def test_flat_tree_reports_folders_without_children(self):
        files, bare = parse_tree_paths(FLAT_ROOT)
        self.assertEqual((files, bare), ([], ["100APPLE", "101APPLE"]))
        self.assertEqual(parse_tree_paths(FLAT_100)[0], ["IMG_0001.MOV", "IMG_0002.HEIC", "IMG_0002.AAE"])

    def test_nested_tree_builds_paths_from_indentation(self):
        files, bare = parse_tree_paths(NESTED)
        self.assertEqual(files, ["100APPLE/IMG_0001.MOV", "100APPLE/IMG_0002.HEIC", "101APPLE/IMG_1001.MOV",
                                 "101APPLE/sub/deep.MP4", "notes.txt"])
        self.assertEqual(bare, [])

    def test_space_indented_tree(self):
        files, _ = parse_tree_paths("|-a/\n   |-b.mov\n|-c.mov\n")
        self.assertEqual(files, ["a/b.mov", "c.mov"])


class FakeIos:
    """Flat tree answers per path, and pull that writes the file where go-ios would."""

    def __init__(self, pull_as_directory=False, fail_pull=False):
        self.calls, self.pull_as_directory, self.fail_pull = [], pull_as_directory, fail_pull
        self.trees = {"/DCIM": FLAT_ROOT, "/DCIM/100APPLE": FLAT_100, "/DCIM/101APPLE": FLAT_101}

    def __call__(self, args, timeout):
        verb = args[2] if not args[2].startswith("--app") else args[3]
        self.calls.append(args)
        if verb == "tree":
            path = next(a for a in args if a.startswith("--path=")).split("=", 1)[1]
            return subprocess.CompletedProcess(args, 0, self.trees[path], "")
        if verb == "pull":
            dst = Path(next(a for a in args if a.startswith("--dstPath=")).split("=", 1)[1])
            if self.fail_pull:
                return subprocess.CompletedProcess(args, 0, '{"level":"ERROR","msg":"x","err":"afc 7"}', "")
            if self.pull_as_directory:
                dst.mkdir(parents=True)
                dst = dst / "IMG"
            dst.write_bytes(b"clip")
        return subprocess.CompletedProcess(args, 0, "", "")


class ListingAndPullTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "From iPhone"

    def tearDown(self):
        self.temp.cleanup()

    def test_camera_roll_is_newest_first_with_kinds(self):
        entries = Phone("ios", None, run=FakeIos()).camera_roll()
        self.assertEqual([e["path"] for e in entries][:2], ["/DCIM/101APPLE/IMG_1001.MOV", "/DCIM/100APPLE/IMG_0002.HEIC"])
        self.assertEqual({e["name"]: e["kind"] for e in entries}["IMG_0002.AAE"], "other")
        self.assertEqual({e["source"] for e in entries}, {"camera roll"})

    def test_pull_moves_the_one_file_and_removes_the_temp_folder(self):
        for as_directory in (False, True):
            with self.subTest(as_directory=as_directory):
                ios = FakeIos(pull_as_directory=as_directory)
                first = Phone("ios", None, run=ios).pull("/DCIM/100APPLE/IMG_0001.MOV", self.folder)
                second = Phone("ios", None, run=ios).pull("/DCIM/100APPLE/IMG_0001.MOV", self.folder)
                self.assertEqual(first.read_bytes(), b"clip")
                self.assertEqual(second.name, f"{first.stem} (2){first.suffix}")
                self.assertEqual([p.name for p in self.folder.iterdir() if p.name.startswith(".pull-")], [])
                self.assertNotIn("--app", " ".join(ios.calls[0]))
                for item in self.folder.iterdir():
                    item.unlink()

    def test_failed_pull_leaves_nothing_behind(self):
        with self.assertRaises(phone_files.UsbCopyError):
            Phone("ios", None, run=FakeIos(fail_pull=True)).pull("/DCIM/100APPLE/IMG_0001.MOV", self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_no_call_deletes_or_writes_on_the_phone(self):
        ios = FakeIos()
        phone = Phone("ios", "com.example.runner", run=ios)
        phone.camera_roll()
        phone.pull("Documents/clip.mov", self.folder)
        verbs = {a[3] if a[2].startswith("--app") else a[2] for a in ios.calls}
        self.assertLessEqual(verbs, {"tree", "pull"})
        self.assertIn("--app=com.example.runner", ios.calls[-1])

    def test_job_copies_records_and_refuses_when_the_phone_is_busy(self):
        copies = Copies(Path(self.temp.name) / "copies.json")
        job = PullJob(lambda: Phone("ios", None, run=FakeIos()), self.folder, copies, lambda: "a post")
        with self.assertRaisesRegex(ValueError, "busy with a post"):
            job.start(["/DCIM/100APPLE/IMG_0001.MOV"])
        job = PullJob(lambda: Phone("ios", None, run=FakeIos()), self.folder, copies, lambda: None)
        with self.assertRaises(ValueError):
            job.start(["/DCIM/../etc/passwd"])
        job.start(["/DCIM/100APPLE/IMG_0001.MOV", "/DCIM/101APPLE/IMG_1001.MOV"])
        deadline = time.time() + 10
        while job.status()["running"] and time.time() < deadline:
            time.sleep(0.02)
        status = job.status()
        self.assertEqual((status["done"], status["errors"]), (2, []))
        self.assertTrue(copies.local("/DCIM/101APPLE/IMG_1001.MOV").is_file())


class NameTests(unittest.TestCase):
    def test_safe_filename(self):
        cases = {"../../evil.mp4": "evil.mp4", "C:\\Users\\x\\a.mov": "a.mov", "C:a.mov": "a.mov", "..hidden": "hidden",
                 "con.txt": "_con.txt", "NUL": "_NUL", "a<b>:c|d?.mov": "a_b__c_d_.mov", "x\x00y\n.mp4": "x_y_.mp4",
                 "trail. ": "trail", "": "file", "...": "file", "dir/sub/name.mp4": "name.mp4"}
        for raw, expected in cases.items():
            self.assertEqual(safe_filename(raw), expected, raw)
        self.assertLessEqual(len(safe_filename("a" * 400 + ".mov")), 150)
        self.assertTrue(safe_filename("a" * 400 + ".mov").endswith(".mov"))

    def test_unique_path_counts_up_and_respects_partial_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "a.mov").write_bytes(b"x")
            (folder / "a (2).mov.part").write_bytes(b"x")
            self.assertEqual(unique_path(folder, "a.mov").name, "a (3).mov")


if __name__ == "__main__":
    unittest.main()
