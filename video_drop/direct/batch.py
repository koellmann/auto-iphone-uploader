"""Many videos at once: a folder, a text file with one path per line, or single files.

Texts and approvals stay where they are, in the editor. A video nobody confirmed yet only joins
the review queue; run the same command again after confirming it.
"""

from __future__ import annotations

from pathlib import Path

from .. import release_run
from ..core import digest
from ..watch import complete_video, eligible
from .runner import NAMES, PROVIDERS, approved_post, database, destination, enqueue


def files(sources: list[Path]) -> list[Path]:
    found: list[Path] = []
    for source in sources:
        if source.is_dir():
            found += sorted(path for path in source.iterdir() if eligible(path))
        elif source.suffix.lower() == ".txt":
            lines = source.read_text(encoding="utf-8-sig").splitlines()
            found += [source.parent / line.strip().strip('"') for line in lines if line.strip()]
        else:
            found.append(source)
    return list(dict.fromkeys(path.resolve() for path in found))


def add(state: Path, sources: list[Path], *, post_now: bool = False, say=lambda line: None) -> list[dict]:
    """Put every confirmed video in the upload line. One that cannot go never stops the others."""
    rows = []
    with database(state) as store:
        for path in files(sources):
            row = {"file": path.name, "releaseId": None, "queued": [], "note": ""}
            rows.append(row)
            try:
                if not path.is_file():
                    raise ValueError("the file is missing")
                known = store.db.execute("SELECT id FROM release WHERE sha256=?", (digest(path),)).fetchone()
                if known is None:
                    if not eligible(path) or not complete_video(path):
                        raise ValueError("the video is still exporting or cannot be played to the end")
                    release = store.import_file(path)
                else:
                    release = store.release(known[0])
                row["releaseId"] = release["id"]
                if post_now and release["delivery_mode"] != "post_now":
                    release = store.set_delivery_mode(release["id"], "post_now")
                row["queued"], row["note"] = send(store, release)
            except (ValueError, OSError) as exc:
                row["note"] = str(exc)
            say(f"{path.name}: {row['note']}")
    return rows


def send(store, release: dict) -> tuple[list[str], str]:
    ours = [platform for platform in release["directPlatforms"] if destination(release, platform)["status"] == "pending"]
    if not ours:
        started = any(destination(release, platform)["status"] != "pending" for platform in PROVIDERS)
        return [], ("already sent" if started else
                    "in the review queue; no account of this video uploads from this PC in its posting mode")
    confirmed = [platform for platform in ours if destination(release, platform)["revision_hash"]]
    if not confirmed:
        return [], "in the review queue; confirm its text in the editor, then run this again"
    if refusal := release_run.mode_refusal(release, release["delivery_mode"]):
        return [], refusal
    queued, refused = [], []
    for platform in confirmed:
        try:
            PROVIDERS[platform].check_file(approved_post(store, release, platform).source)
            queued += enqueue(store, release, [platform])
        except ValueError as exc:
            refused.append(f"{NAMES[platform]}: {exc}")
    waiting = [NAMES[platform] for platform in ours if platform not in confirmed]
    return queued, "; ".join([*([f"in line for {' and '.join(NAMES[p] for p in queued)}"] if queued else []), *refused,
                              *([f"{' and '.join(waiting)} not confirmed yet"] if waiting else [])])
