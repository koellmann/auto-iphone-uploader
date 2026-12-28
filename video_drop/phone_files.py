"""Read files off the iPhone over USB and copy them to this PC. Nothing here changes the phone.

go-ios reaches two places with ``ios fsync``: the device's media folder (no ``--app``; the camera
roll is ``/DCIM/<NNNAPPLE>/IMG_xxxx.MOV``) and the phone driver's container (``--app=<bundle>``;
its ``Documents`` folder is what Files shows as On My iPhone > Auto iPhone Uploader). Only
``tree`` and ``pull`` are ever sent: there is no ``rm`` or ``push`` in this module.

A copy lands in one folder on the PC. Nothing is added to the queue by itself: camera clips are
raw footage, and the owner adds a finished one with the queue's own import.
"""

from __future__ import annotations

import json
import posixpath
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Callable

from .usb_copy import Run, UsbCopyError, _default_run, fsync

DESTINATION = Path.home() / "Videos" / "Auto iPhone Uploader" / "From iPhone"
CAMERA_ROLL = "/DCIM"
APP_ROOT = "Documents"
PULL_TIMEOUT = 1200.0
TREE_DEPTH = 3
VIDEO_TYPES = {".mov", ".mp4", ".m4v"}
PHOTO_TYPES = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".gif", ".dng", ".webp", ".tif", ".tiff"}
RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}

# go-ios drives the phone one call at a time: a listing, a thumbnail and a copy all take this.
ACCESS = threading.Lock()


def kind_of(name: str) -> str:
    suffix = posixpath.splitext(name)[1].lower()
    return "video" if suffix in VIDEO_TYPES else "photo" if suffix in PHOTO_TYPES else "other"


def safe_filename(name: str) -> str:
    """A file name that is safe to create on Windows: base name only, no reserved names or odd characters."""
    base = str(name).replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"^[A-Za-z]:", "", base)
    base = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", base).lstrip(". ").rstrip(". ")
    if base.split(".")[0].rstrip().lower() in RESERVED:
        base = f"_{base}"
    if len(base) > 150:
        keep = posixpath.splitext(base)[1][:20]
        base = base[:150 - len(keep)] + keep
    return base or "file"


def unique_path(folder: Path, name: str) -> Path:
    """``folder/name``, or ``name (2).ext`` and so on when that name (or its partial file) is taken."""
    name = safe_filename(name)
    stem, suffix = posixpath.splitext(name)
    candidate, n = Path(folder) / name, 1
    while candidate.exists() or candidate.with_name(candidate.name + ".part").exists():
        n += 1
        candidate = Path(folder) / f"{stem} ({n}){suffix}"
    return candidate


# Depth comes from the characters before "|-" (any run of pipes, spaces and tabs), so this takes an
# indented recursive tree and the flat one the app folder prints. go-ios 1.3.2 lists the camera roll
# recursively WITHOUT indents, which this cannot place: parse_camera_roll reads that one.
TREE_LINE = re.compile(r"^([| \t]*)\|-(.+)$")


def parse_tree_paths(output: str) -> tuple[list[str], list[str]]:
    """Files (paths under the tree's root) and the folders that showed no children.

    A flat tree lists a folder and none of its contents, so those folders come back for a
    ``tree`` call of their own; an empty folder costs one extra call and returns nothing.
    """
    files: list[str] = []
    folders: list[dict] = []
    stack: list[dict] = []
    for line in output.splitlines():
        match = TREE_LINE.match(line.rstrip())
        if not match:
            continue
        indent, name = len(match.group(1)), match.group(2)
        while stack and stack[-1]["indent"] >= indent:
            stack.pop()
        if stack:
            stack[-1]["children"] = True
        parent = "/".join(f["name"] for f in stack)
        if name.endswith("/"):
            folder = {"name": name.rstrip("/"), "indent": indent, "children": False,
                      "path": f"{parent}/{name.rstrip('/')}" if parent else name.rstrip("/")}
            folders.append(folder)
            stack.append(folder)
        else:
            files.append(f"{parent}/{name}" if parent else name)
    return files, [f["path"] for f in folders if not f["children"]]


def parse_camera_roll(output: str) -> list[str]:
    """Files of the ``NNNAPPLE`` folders as "108APPLE/IMG_1.MOV".

    Reads go-ios 1.3.2's recursive listing without indents; an indented one returns nothing and
    is left to parse_tree_paths. Those folders hold only files, so each file
    line belongs to the last folder line. Files under any other folder (.MISC) are not camera roll.
    """
    if re.search(r"^[| \t]+\|-", output, re.MULTILINE):
        return []
    files, folder = [], ""
    for line in output.splitlines():
        match = TREE_LINE.match(line.rstrip())
        if not match:
            continue
        name = match.group(2)
        if name.endswith("/"):
            folder = name.rstrip("/") if re.fullmatch(r"\d{3}APPLE", name.rstrip("/")) else ""
        elif folder:
            files.append(f"{folder}/{name}")
    return files


def sort_key(entry: dict) -> tuple[int, int, str]:
    """Newer first when sorted in reverse: higher folder number, then higher IMG number."""
    folder = re.match(r"(\d+)", posixpath.basename(posixpath.dirname(entry["path"])))
    image = re.findall(r"\d+", entry["name"])
    return (int(folder.group(1)) if folder else 0, int(image[-1]) if image else 0, entry["name"])


def entry_for(path: str, source: str) -> dict:
    name = posixpath.basename(path)
    return {"path": path, "name": name, "kind": kind_of(name), "source": source}


class Phone:
    def __init__(self, ios: str, bundle: str | None, udid: str | None = None, run: Run = _default_run):
        self.ios, self.bundle, self.udid, self.run = ios, bundle, udid, run

    def fsync(self, *args: str, app: bool = False, timeout: float = 120.0) -> str:
        return fsync(self.ios, *args, bundle=self.bundle if app else None, udid=self.udid, run=self.run,
                     timeout=timeout)

    def tree(self, root: str, *, app: bool = False, depth: int = 0) -> list[str]:
        """Every file under ``root`` as a path relative to it."""
        files, bare = parse_tree_paths(self.fsync("tree", f"--path={root}", app=app))
        if depth < TREE_DEPTH:
            for folder in bare:
                files += [f"{folder}/{item}" for item in self.tree(f"{root}/{folder}", app=app, depth=depth + 1)]
        return files

    def camera_roll(self) -> list[dict]:
        files = parse_camera_roll(self.fsync("tree", f"--path={CAMERA_ROLL}")) or self.tree(CAMERA_ROLL)
        entries = [entry_for(f"{CAMERA_ROLL}/{rel}", "camera roll") for rel in files]
        return sorted(entries, key=sort_key, reverse=True)

    def app_folder(self) -> list[dict]:
        if not self.bundle:
            return []
        entries = [entry_for(f"{APP_ROOT}/{rel}", "app folder") for rel in self.tree(APP_ROOT, app=True)]
        return sorted(entries, key=sort_key, reverse=True)

    def pull(self, phone_path: str, folder: Path, *, timeout: float = PULL_TIMEOUT) -> Path:
        """Copy one phone file into ``folder`` and return where it landed.

        Whether go-ios takes ``--dstPath`` as a file or a folder is UNVERIFIED, so it pulls into a
        fresh temp folder, aims at ``<temp>/<name>`` (right either way) and moves the one file
        that appeared. Absolute paths are the media folder, relative ones the driver's container.
        """
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        name = safe_filename(posixpath.basename(phone_path))
        temp = Path(tempfile.mkdtemp(prefix=".pull-", dir=folder))
        try:
            self.fsync("pull", f"--srcPath={phone_path}", f"--dstPath={temp / name}",
                       app=not phone_path.startswith("/"), timeout=timeout)
            found = [item for item in temp.rglob("*") if item.is_file()]
            if len(found) != 1 or found[0].stat().st_size == 0:
                raise UsbCopyError(f"{name} did not arrive from the iPhone")
            target = unique_path(folder, name)
            shutil.move(str(found[0]), target)
            return target
        finally:
            shutil.rmtree(temp, ignore_errors=True)


def valid_phone_path(path: object) -> bool:
    """A path this module may pull: inside the camera roll or the app's Documents, no ``..``."""
    return (isinstance(path, str) and "\\" not in path and "\x00" not in path
            and (path.startswith(CAMERA_ROLL + "/") or path.startswith(APP_ROOT + "/"))
            and ".." not in path.split("/"))


class Copies:
    """Which phone files are already on this PC: phone path -> local file, in one small JSON file."""

    def __init__(self, record: Path):
        self.record, self.lock = Path(record), threading.Lock()

    def _read(self) -> dict:
        try:
            value = json.loads(self.record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def local(self, phone_path: str) -> Path | None:
        with self.lock:
            found = self._read().get(phone_path)
        return Path(found) if isinstance(found, str) and Path(found).is_file() else None

    def add(self, phone_path: str, local: Path) -> None:
        with self.lock:
            copies = self._read()
            copies[phone_path] = str(local)
            self.record.parent.mkdir(parents=True, exist_ok=True)
            self.record.write_text(json.dumps(copies), encoding="utf-8")


class PullJob:
    """Copies the chosen phone files, one at a time, in one background thread."""

    def __init__(self, phone: Callable[[], Phone], folder: Path, copies: Copies, busy: Callable[[], str | None]):
        self.phone, self.folder, self.copies, self.busy = phone, Path(folder), copies, busy
        self._state: dict = {"running": False, "total": 0, "done": 0, "current": "", "errors": [], "files": {}}
        self._state_lock = threading.Lock()

    def status(self) -> dict:
        with self._state_lock:
            return {**self._state, "errors": list(self._state["errors"]), "files": dict(self._state["files"])}

    def start(self, paths: list[str]) -> dict:
        if not paths or not all(valid_phone_path(p) for p in paths):
            raise ValueError("Choose files from the iPhone list")
        if reason := self.busy():
            raise ValueError(f"The iPhone is busy with {reason}. Copy after it finishes")
        if not ACCESS.acquire(blocking=False):
            raise ValueError("The iPhone is already being read. Try again in a moment")
        with self._state_lock:
            self._state = {"running": True, "total": len(paths), "done": 0, "current": "", "errors": [], "files": {}}
        try:
            phone = self.phone()
            threading.Thread(target=self._work, args=(phone, list(paths)), name="video-drop-phone-pull",
                             daemon=True).start()
        except BaseException:
            ACCESS.release()
            raise
        return self.status()

    def _set(self, **changes) -> None:
        with self._state_lock:
            self._state.update(changes)

    def _work(self, phone: Phone, paths: list[str]) -> None:
        try:
            for path in paths:
                if reason := self.busy():
                    self._fail(path, f"stopped: the iPhone is busy with {reason}")
                    break
                self._set(current=posixpath.basename(path))
                try:
                    local = self.copies.local(path) or phone.pull(path, self.folder)
                    self.copies.add(path, local)
                    with self._state_lock:
                        self._state["files"][path] = str(local)
                except (UsbCopyError, OSError) as exc:
                    self._fail(path, str(exc))
                with self._state_lock:
                    self._state["done"] += 1
        finally:
            self._set(running=False, current="")
            ACCESS.release()

    def _fail(self, path: str, message: str) -> None:
        with self._state_lock:
            self._state["errors"].append({"path": path, "error": message})
