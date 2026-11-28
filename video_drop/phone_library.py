"""The iPhone's clips as a cached library: names from the camera roll, then dates, lengths and thumbnails.

Everything reads and nothing writes on the phone. Each enhancement is its own step, so a failure
removes only that one:

- names and sort order: ``tree`` of /DCIM (video_drop/phone_files.py);
- dates, lengths, sizes: the phone's Photos database, pulled to ``.state/phone-library/`` and
  opened read-only (UNVERIFIED on iOS 27.2: column names vary by iOS version);
- thumbnails: the phone's own cached thumbnails under /PhotoData/Thumbnails/V2 (UNVERIFIED), or
  ffmpeg on the local copy of a clip that is already on this PC.

The list is read when the owner asks (or once when the phone connects) and then served from
``listing.json``; there is no timer.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .phone_files import ACCESS, CAMERA_ROLL, Copies, Phone, sort_key
from .usb_copy import UsbCopyError

PHOTOS_DB = "/PhotoData/Photos.sqlite"
THUMBNAILS = "/PhotoData/Thumbnails/V2"
APPLE_EPOCH = 978307200  # Core Data counts seconds from 2001-01-01 UTC
THUMBNAIL_LIMIT = 60
THUMBNAIL_CANDIDATES = 3
THUMBNAIL_RETRY_SECONDS = 600
ASSET_COLUMNS = ("ZFILENAME", "ZDIRECTORY", "ZDATECREATED", "ZDURATION", "ZKIND", "ZWIDTH", "ZHEIGHT",
                 "ZTRASHEDSTATE", "ZHIDDEN")


def read_assets(database: Path) -> dict[tuple[str, str], dict]:
    """ZASSET rows keyed by (camera-roll folder, file name); trashed and hidden ones are marked ``skip``."""
    con = sqlite3.connect(f"{Path(database).as_uri()}?mode=ro", uri=True)
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(ZASSET)")}
        if "ZFILENAME" not in columns:
            raise ValueError("the Photos database has no file names")
        select = ", ".join(name if name in columns else f"NULL AS {name}" for name in ASSET_COLUMNS)
        found = {}
        for name, directory, created, duration, kind, width, height, trashed, hidden in con.execute(
                f"SELECT {select} FROM ZASSET"):
            if not isinstance(name, str):
                continue
            folder = posixpath.basename(str(directory or "").rstrip("/"))
            found[(folder, name)] = {
                "created": created + APPLE_EPOCH if isinstance(created, (int, float)) else None,
                "duration": round(duration, 1) if isinstance(duration, (int, float)) and kind in (None, 1) else None,
                "width": int(width) if isinstance(width, (int, float)) and width > 0 else None,
                "height": int(height) if isinstance(height, (int, float)) and height > 0 else None,
                "skip": bool(trashed) or bool(hidden)}
        return found
    finally:
        con.close()


def merge_assets(entries: list[dict], assets: dict[tuple[str, str], dict]) -> list[dict]:
    """Entries with dates and lengths added, hidden and trashed ones dropped, newest first."""
    by_name = {name: meta for (_, name), meta in assets.items()}
    merged = []
    for entry in entries:
        folder = posixpath.basename(posixpath.dirname(entry["path"]))
        meta = assets.get((folder, entry["name"])) or by_name.get(entry["name"])
        if entry["source"] != "camera roll" or meta is None:
            merged.append({**entry, "created": None, "duration": None, "width": None, "height": None})
        elif not meta["skip"]:
            merged.append({**entry, **{key: meta[key] for key in ("created", "duration", "width", "height")}})
    return sorted(merged, key=lambda e: (e.get("created") or 0, sort_key(e)), reverse=True)


def _replace(source: Path, target: Path) -> None:
    target.unlink(missing_ok=True)
    shutil.move(str(source), target)


class Library:
    def __init__(self, state: Path, phone: Callable[[], Phone], copies: Copies, busy: Callable[[], str | None]):
        self.dir = Path(state) / "phone-library"
        self.listing_file = self.dir / "listing.json"
        self.thumbs = self.dir / "thumbs"
        self.phone, self.copies, self.busy = phone, copies, busy
        self._lock = threading.Lock()
        self._refreshing = False
        self._error = ""

    def _saved(self) -> dict:
        try:
            value = json.loads(self.listing_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _save(self, saved: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temp = self.listing_file.with_suffix(".tmp")
        temp.write_text(json.dumps(saved), encoding="utf-8")
        os.replace(temp, self.listing_file)

    def snapshot(self) -> dict:
        saved = self._saved()
        new = set(saved.get("new", []))
        entries = []
        for entry in saved.get("entries", []):
            local = self.copies.local(entry["path"])
            entries.append({**entry, "onPc": local is not None, "localPath": str(local) if local else "",
                            "isNew": entry["path"] in new})
        with self._lock:
            refreshing, error = self._refreshing, self._error
        return {"entries": entries, "at": saved.get("at"), "refreshing": refreshing, "error": error,
                "newCount": sum(1 for e in entries if e["isNew"] and e["kind"] == "video")}

    def mark_seen(self) -> None:
        saved = self._saved()
        if saved.get("new"):
            self._save({**saved, "new": []})

    def refresh(self) -> None:
        """Read the phone in the background; the result lands in listing.json."""
        if reason := self.busy():
            raise ValueError(f"The iPhone is busy with {reason}. Refresh after it finishes")
        if not ACCESS.acquire(blocking=False):
            raise ValueError("The iPhone is already being read. Try again in a moment")
        try:
            phone = self.phone()
            with self._lock:
                self._refreshing, self._error = True, ""
            threading.Thread(target=self._read, args=(phone,), name="video-drop-phone-library", daemon=True).start()
        except BaseException:
            ACCESS.release()
            raise

    def _read(self, phone: Phone) -> None:
        try:
            entries = phone.camera_roll()
            try:
                entries += phone.app_folder()
            except UsbCopyError:
                pass  # the camera roll still lists without the driver's folder
            saved = self._saved()
            entries, key = self._with_metadata(phone, entries, saved)
            before = {e["path"] for e in saved.get("entries", [])}
            new = [] if not before else sorted(
                {*saved.get("new", []), *(e["path"] for e in entries if e["path"] not in before)})
            self._save({"entries": entries, "at": time.time(), "new": new, "metaKey": key})
        except (UsbCopyError, OSError, ValueError) as exc:
            with self._lock:
                self._error = str(exc)
        finally:
            with self._lock:
                self._refreshing = False
            ACCESS.release()

    def _with_metadata(self, phone: Phone, entries: list[dict], saved: dict) -> tuple[list[dict], str]:
        """Entries with dates and lengths from the Photos database, and that listing's key.

        Any failed step leaves names alone and an empty key, so the next refresh tries again.
        """
        camera = [e for e in entries if e["source"] == "camera roll"]
        key = hashlib.sha1("\n".join(sorted(e["path"] for e in camera)).encode()).hexdigest()
        database = self.dir / "Photos.sqlite"
        try:
            if saved.get("metaKey") != key or not database.is_file():
                self._pull_database(phone, database)
            return merge_assets(entries, read_assets(database)), key
        except (UsbCopyError, OSError, ValueError, sqlite3.Error):
            return merge_assets(entries, {}), ""

    def _pull_database(self, phone: Phone, database: Path) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.dir) as temp:
            phone.pull(PHOTOS_DB, Path(temp))
            for suffix in ("-wal", "-shm"):
                try:
                    phone.pull(PHOTOS_DB + suffix, Path(temp))
                except UsbCopyError:
                    pass  # the phone had no such file
            for suffix in ("", "-wal", "-shm"):
                database.with_name(database.name + suffix).unlink(missing_ok=True)
                if (pulled := Path(temp) / f"Photos.sqlite{suffix}").is_file():
                    shutil.move(str(pulled), database.with_name(database.name + suffix))

    def thumbnail(self, path: str) -> Path | None:
        """A cached thumbnail for a listed file, made on first request; None when there is none."""
        target = self.thumbs / (hashlib.sha1(path.encode()).hexdigest() + ".jpg")
        if target.is_file():
            return target
        entry = next((e for e in self._saved().get("entries", []) if e["path"] == path), None)
        if entry is None:
            return None
        if (local := self.copies.local(path)) is not None and self._from_local(local, target):
            return target
        ranked = [e for e in self._saved().get("entries", []) if e["kind"] == entry["kind"]]
        if entry["source"] != "camera roll" or ranked.index(entry) >= THUMBNAIL_LIMIT:
            return None
        missing = target.with_suffix(".none")
        if missing.is_file() and time.time() - missing.stat().st_mtime < THUMBNAIL_RETRY_SECONDS:
            return None
        if self.busy() or not ACCESS.acquire(timeout=30):
            return None
        try:
            found = self._from_phone(self.phone(), path, target)
        except (UsbCopyError, OSError, ValueError):
            found = False
        finally:
            ACCESS.release()
        if not found:
            self.thumbs.mkdir(parents=True, exist_ok=True)
            missing.touch()
        return target if found else None

    def _from_local(self, source: Path, target: Path) -> bool:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return False
        self.thumbs.mkdir(parents=True, exist_ok=True)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        for seek in ("1", "0"):
            try:
                done = subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-y", "-ss", seek, "-i", str(source),
                                       "-frames:v", "1", "-vf", "scale=360:-2", str(target)],
                                      capture_output=True, timeout=60, creationflags=flags)
            except (OSError, subprocess.TimeoutExpired):
                return False
            if done.returncode == 0 and target.is_file() and target.stat().st_size:
                return True
        target.unlink(missing_ok=True)
        return False

    def _from_phone(self, phone: Phone, path: str, target: Path) -> bool:
        root = f"{THUMBNAILS}{path}"
        names = [n for n in phone.tree(root) if n.lower().endswith((".jpg", ".jpeg"))][:THUMBNAIL_CANDIDATES]
        self.thumbs.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.thumbs) as temp:
            pulled = [phone.pull(f"{root}/{name}", Path(temp)) for name in names]
            if not pulled:
                return False
            _replace(max(pulled, key=lambda item: item.stat().st_size), target)
        return True
