"""Sign in on Google's and Meta's own pages; the answer comes back to this PC only.

The browser returns to a one-time listener on the loopback address. No password is ever typed
here: the owner signs in on the platform's page, and only the granted token is kept (vault.py).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from . import instagram, youtube
from .http import Http, error_text
from .provider import Stopped
from .vault import Vault

GOOGLE_CONSENT = "https://accounts.google.com/o/oauth2/v2/auth"
# youtube.upload sends the video and its cover. Only youtube.readonly shows which channel the
# sign-in opens and reads the finished post back.
GOOGLE_SCOPES = ("https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly")
META_CONSENT = f"https://www.facebook.com/{instagram.API_VERSION}/dialog/oauth"
META_SCOPES = ("instagram_basic", "instagram_content_publish", "pages_show_list", "pages_read_engagement",
               "business_management")
# Meta wants the exact return address in the app's settings, so this port is fixed.
META_PORT = 28765
META_RETURN = f"http://localhost:{META_PORT}/"
WAIT_SECONDS = 600
PAGE = "<!doctype html><meta charset=utf-8><title>Auto iPhone Uploader</title><p>{} You can close this tab.</p>"


def answer_from_browser(consent, port: int = 0, *, open_page=webbrowser.open, wait: float = WAIT_SECONDS) -> tuple[str, str]:
    """Open ``consent(return port, state)`` and wait for its redirect. Returns (code, return port)."""
    state = secrets.token_urlsafe(24)
    got: dict[str, str] = {}

    class Return(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
            ours = secrets.compare_digest(query.get("state", ""), state) and ("code" in query or "error" in query)
            if ours:
                got.update(query)
            body = PAGE.format("Sign-in received." if ours and "code" in query else "No sign-in was received.").encode()
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            """The request line holds the sign-in code."""

    try:
        server = HTTPServer(("127.0.0.1", port), Return)
    except OSError:
        raise Stopped(f"Port {port} is in use; close the other sign-in window and try again") from None
    with server:
        server.timeout = 1
        open_page(consent(server.server_port, state))
        ends = time.monotonic() + wait
        while not got and time.monotonic() < ends:
            server.handle_request()
        port = server.server_port
    if "code" not in got:
        raise Stopped("The sign-in was cancelled" if got else "No sign-in came back in time; run the command again")
    return got["code"], str(port)


def google_client(path: Path) -> dict:
    """The file Google gives for a "Desktop app" client."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))["installed"]
        return {"kind": "google", "client_id": data["client_id"], "client_secret": data["client_secret"]}
    except (OSError, ValueError, KeyError, TypeError):
        raise Stopped(f"{path.name} is not the JSON file of a Google client of type Desktop app") from None


def _pick(found: list[str], names: list[str], wanted: str, platform: str) -> str:
    """The accounts.json name this sign-in belongs to."""
    from ..accounts import same_account

    for name in ([wanted] if wanted else names):
        if any(value and same_account(value, name) for value in found):
            return name
    shown = " / ".join(value for value in found if value)
    raise Stopped(f"You signed in to {shown!r}, which is not {wanted!r}; nothing was saved" if wanted else
                  f"You signed in to {shown!r}, which is not a {platform} account in accounts.json; nothing was saved")


def youtube_account(vault: Vault, client: dict, names: list[str], wanted: str = "", *, http: Http | None = None,
                    endpoints: youtube.Endpoints = youtube.Endpoints(), open_page=webbrowser.open) -> list[str]:
    http = http or Http()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    code, port = answer_from_browser(lambda port, state: f"{GOOGLE_CONSENT}?" + urlencode({
        "client_id": client["client_id"], "redirect_uri": f"http://127.0.0.1:{port}", "response_type": "code",
        "scope": " ".join(GOOGLE_SCOPES), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent select_account"}), open_page=open_page)
    answer = http.send("POST", endpoints.token, data={
        "client_id": client["client_id"], "client_secret": client["client_secret"], "code": code,
        "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": f"http://127.0.0.1:{port}"})
    if not answer.ok:
        raise Stopped(f"Google did not finish the sign-in: {error_text(answer)}")
    granted = answer.json()
    if not set(GOOGLE_SCOPES) <= set(granted.get("scope", "").split()) or not granted.get("refresh_token"):
        raise Stopped("Google did not grant both YouTube permissions; run the command again and tick both boxes")
    answer = http.read(f"{endpoints.api}/channels", params=youtube.CHANNEL_QUERY,
                       headers={"Authorization": f"Bearer {granted['access_token']}"})
    if not answer.ok:
        raise Stopped(f"YouTube did not show the signed-in channel: {error_text(answer)}")
    channel = youtube.signed_in_channel(answer.json())
    name = _pick([channel["title"], channel["handle"]], names, wanted, "YouTube")
    ends = granted.get("refresh_token_expires_in")
    vault.connect("youtube", name, {"id": channel["id"], "refresh_token": granted["refresh_token"], "ends": (
        datetime.fromtimestamp(time.time() + int(ends), timezone.utc).isoformat() if ends else "")}, client)
    return [name]


def instagram_accounts(vault: Vault, client: dict, names: list[str], wanted: str = "", *, user_token: str = "",
                       http: Http | None = None, endpoints: instagram.Endpoints = instagram.Endpoints(),
                       open_page=webbrowser.open) -> list[str]:
    """Connect every accounts.json account this sign-in manages. ``user_token``: from Meta's own
    Graph API Explorer, for an app whose settings refuse the return address."""
    http = http or Http()

    def ask(path: str, **params) -> dict:
        answer = http.read(f"{endpoints.graph}/{path}", params=params)
        if not answer.ok:
            raise Stopped(f"Meta did not finish the sign-in: {error_text(answer)}")
        return answer.json()

    keys = {"client_id": client["client_id"], "client_secret": client["client_secret"]}
    if not user_token:
        code, _ = answer_from_browser(lambda _port, state: f"{META_CONSENT}?" + urlencode({
            "client_id": client["client_id"], "redirect_uri": META_RETURN, "state": state, "response_type": "code",
            "scope": ",".join(META_SCOPES)}), META_PORT, open_page=open_page)
        user_token = ask("oauth/access_token", **keys, redirect_uri=META_RETURN, code=code)["access_token"]
    # A Page token taken from a 60-day user token has no end date of its own.
    long = ask("oauth/access_token", **keys, grant_type="fb_exchange_token", fb_exchange_token=user_token)["access_token"]
    pages = ask("me/accounts", fields="id,access_token,instagram_business_account{id,username}", limit=100,
                access_token=long).get("data", [])
    found = {page["instagram_business_account"]["username"]: page for page in pages if page.get("instagram_business_account")}
    if not found:
        raise Stopped("No Facebook Page with a linked professional Instagram account came back; link them, then tick "
                      "both the Page and the Instagram account in Meta's window")
    connected = []
    for username, page in found.items():
        try:
            name = _pick([username], names, wanted, "Instagram")
        except Stopped:
            continue
        ends = ask("debug_token", input_token=page["access_token"],
                   access_token=f"{client['client_id']}|{client['client_secret']}").get("data", {}).get("expires_at") or 0
        vault.connect("instagram", name, {
            "id": str(page["instagram_business_account"]["id"]), "token": page["access_token"],
            "ends": datetime.fromtimestamp(ends, timezone.utc).isoformat() if ends else ""}, client)
        connected.append(name)
    if not connected:
        raise Stopped(f"This sign-in manages {', '.join(found)}; none of them is {wanted or 'an Instagram account in accounts.json'}. "
                      "Nothing was saved")
    return connected
