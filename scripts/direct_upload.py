"""Uploads from this PC through YouTube's and Instagram's official APIs.

    python scripts/direct_upload.py signin youtube --client <file.json>
    python scripts/direct_upload.py signin instagram
    python scripts/direct_upload.py status
    python scripts/direct_upload.py batch <folder | list.txt | videos>
    python scripts/direct_upload.py run

``signin`` opens the platform's own page in your browser; you sign in there, never here.
``batch`` adds the videos to the review queue and sends the ones whose text you confirmed.
docs/direct-uploads.md has the one-time steps on Google's and Meta's pages.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from video_drop import direct_route  # noqa: E402
from video_drop.accounts import load_targets, same_account  # noqa: E402
from video_drop.direct import batch, signin, status  # noqa: E402
from video_drop.direct.http import NoAnswer, scrub  # noqa: E402
from video_drop.direct.runner import CLIENT_KINDS, NAMES, database, drain  # noqa: E402
from video_drop.direct.vault import Vault  # noqa: E402

STATE = Path(os.environ.get("VIDEO_DROP_STATE", ROOT / ".state")).resolve()


def say(line: str) -> None:
    print(line, flush=True)


def sign_in(args) -> None:
    names = getattr(load_targets(STATE), "allowed", {}).get(args.platform, [])
    if args.account and not any(same_account(args.account, name) for name in names):
        raise ValueError(f"Add {args.account} to {args.platform} in {STATE / 'accounts.json'} first")
    if not names:
        raise ValueError(f"Add your {NAMES[args.platform]} account to {STATE / 'accounts.json'} first")
    vault = Vault()
    client = vault.client(CLIENT_KINDS[args.platform])
    if args.platform == "youtube":
        if args.client:
            client = signin.google_client(Path(args.client))
        if client is None:
            raise ValueError("Give the JSON file from Google once: signin youtube --client <file.json>")
        connected = signin.youtube_account(vault, client, names, args.account)
    else:
        if client is None or args.new_app:
            client = {"kind": "meta", "client_id": input("App ID: ").strip(),
                      "client_secret": getpass.getpass("App secret (hidden): ").strip()}
        token = getpass.getpass("User access token (hidden): ").strip() if args.token else ""
        connected = signin.instagram_accounts(vault, client, names, args.account, user_token=token)
    with database(STATE) as store:
        for name in connected:
            direct_route.set_route(store.db, args.platform, name, True)
        with store.db:
            store.db.execute("UPDATE direct_post SET not_before='' WHERE platform=? AND state IN ('queued','check')", (args.platform,))
    say(f"Connected: {', '.join(connected)}. {NAMES[args.platform]} now uploads from this PC on "
        f"{'these accounts' if len(connected) > 1 else 'this account'}.")
    if args.platform == "instagram":
        say("These posts no longer share to Facebook and Threads. To go back: route instagram <account> phone")


def show_status(_args) -> None:
    for row in status.accounts(STATE):
        parts = ["connected" if row["connected"] else f"not connected, missing: {row['missing']}"]
        if row["connected"]:
            parts.append("uploads from this PC" if row["direct"] else "posts go through the iPhone")
            parts.append(row["missing"] if row["uploadsLeft"] is None else f"{row['uploadsLeft']} uploads left today")
        say(f"{NAMES[row['platform']]} {row['account']}: {'; '.join(parts)}")
    with database(STATE) as store:
        for row in store.db.execute("SELECT * FROM direct_post WHERE state!='done' ORDER BY queued_at"):
            say(f"Video {row['release_id']}, {NAMES[row['platform']]}: {row['state']}. {row['note']}")


def send(args) -> None:
    if args.command == "batch":
        batch.add(STATE, args.videos, post_now=args.post_now, say=say)
    results = drain(STATE, say=say)
    done = sum(row["state"] == "done" for row in results)
    say(f"{done} out, {sum(row['state'] == 'stopped' for row in results)} need you, "
        f"{sum(row['state'] in ('queued', 'check') for row in results)} go on later by themselves while the app is open.")


def set_route(args) -> None:
    with database(STATE) as store:
        direct_route.set_route(store.db, args.platform, args.account, args.to == "direct")
    say(f"{NAMES[args.platform]} {args.account}: {'uploads from this PC' if args.to == 'direct' else 'posts go through the iPhone'}")


def sign_out(args) -> None:
    found = Vault().forget(args.platform, args.account)
    with database(STATE) as store:
        direct_route.set_route(store.db, args.platform, args.account, False)
    say("The sign-in was deleted from this PC; posts go through the iPhone again." if found else "No sign-in was saved.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Uploads from this PC to YouTube and Instagram")
    commands = parser.add_subparsers(dest="command", required=True)
    into = commands.add_parser("signin", help="sign in to one platform in your browser")
    into.add_argument("platform", choices=tuple(direct_route.MODES))
    into.add_argument("--account", default="", help="one name from accounts.json; default: the one you sign in to")
    into.add_argument("--client", default="", help="YouTube, first time: the JSON file from Google")
    into.add_argument("--new-app", action="store_true", help="Instagram: ask for the App ID and secret again")
    into.add_argument("--token", action="store_true", help="Instagram: paste a token from Meta's Graph API Explorer")
    into.set_defaults(run=sign_in)
    commands.add_parser("status", help="accounts, uploads left and the line").set_defaults(run=show_status)
    many = commands.add_parser("batch", help="add videos and send the confirmed ones, one after another")
    many.add_argument("videos", nargs="+", type=Path)
    many.add_argument("--post-now", action="store_true", help="set these videos to Post now")
    many.set_defaults(run=send)
    commands.add_parser("run", help="send what is waiting in the line").set_defaults(run=send)
    route = commands.add_parser("route", help="choose the way one account posts")
    route.add_argument("platform", choices=tuple(direct_route.MODES))
    route.add_argument("account")
    route.add_argument("to", choices=("phone", "direct"))
    route.set_defaults(run=set_route)
    out = commands.add_parser("signout", help="delete one saved sign-in")
    out.add_argument("platform", choices=tuple(direct_route.MODES))
    out.add_argument("account")
    out.set_defaults(run=sign_out)
    args = parser.parse_args()
    try:
        args.run(args)
    except (ValueError, NoAnswer, OSError) as exc:
        print(scrub(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. What was sent is saved; the next run looks before it sends anything again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
