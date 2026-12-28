"""Uploads from this PC through YouTube's and Instagram's official APIs.

The rest of the app uses three calls: ``start`` where a run picks its route, ``enqueue`` for a
run that also needs the phone, and ``loop`` for the line that sends them. Accounts that are not
signed in here keep using the iPhone.
"""

from __future__ import annotations

from pathlib import Path

from .runner import NAMES, database, drain, enqueue, loop

__all__ = ["NAMES", "drain", "enqueue", "loop", "start"]


def start(state: Path, release_id: int, mode: str, *, only: str | None = None) -> dict | None:
    """Hand a release to the upload line when nothing in it needs the phone.

    Returns the run to show, or None when a platform of this run still goes through the
    iPhone. ``only``: one platform's own button.
    """
    from .. import release_run

    with database(state) as store:
        release = store.release(release_id)
        if only is not None and only not in release["directPlatforms"]:
            return None
        if refusal := release_run.mode_refusal(release, mode):
            if only is None:
                return None
            raise ValueError(refusal)
        rows = release_run.plan(release, mode)
        ours = [row["platform"] for row in rows if row.get("direct")]
        if not ours or only is None and release_run.runnable(rows):
            return None
        enqueue(store, release, [only] if only else ours)
        rows = [row for row in release_run.plan(store.release(release_id), mode) if only in (None, row["platform"])]
    steps = [{"platform": row["platform"], "state": row["state"], "message": row["note"],
              **({"via": row["via"]} if "via" in row else {})} for row in rows]
    return {"status": "done", "kind": "run", "mode": mode, "releaseId": release_id, "platform": None, "steps": steps,
            "message": "In the upload line of this PC. The list shows each post with its link when it is out."}
