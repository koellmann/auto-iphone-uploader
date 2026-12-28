"""HTTPS calls whose errors never carry a token, an upload address or a query string."""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

import requests

SECRETS = re.compile(r"(?i)((?:access_token|refresh_token|client_secret|fb_exchange_token|input_token|upload_id)"
                     r"[\"']?\s*[=:]\s*[\"']?)[^\s&\"',}]+|\bya29\.[\w.\-]+|\bEAA\w{20,}|\b1//[\w\-]{20,}")


class NoAnswer(OSError):
    """The request may or may not have arrived."""


def scrub(text: str) -> str:
    return SECRETS.sub(lambda match: (match[1] or "") + "[hidden]", str(text))


def error_text(response: requests.Response) -> str:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        error = None
    if isinstance(error, dict):
        message = error.get("error_user_msg") or error.get("message") or ""
    else:
        message = error or ""
    return scrub(re.sub(r"<[^>]+>", "", str(message))[:300]) or f"HTTP {response.status_code}"


class Http:
    def __init__(self, sleep=time.sleep):
        self.session = requests.Session()
        # A .netrc entry would replace the Authorization header.
        self.session.trust_env = False
        self.sleep = sleep

    def send(self, method: str, url: str, *, timeout: float = 60, **kwargs) -> requests.Response:
        try:
            return self.session.request(method, url, timeout=(15, timeout), allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            raise NoAnswer(f"No answer from {urlsplit(url).hostname} ({type(exc).__name__})") from None

    def read(self, url: str, **kwargs) -> requests.Response:
        """A GET is safe to repeat, so short outages stay out of sight."""
        for pause in (2, 5, None):
            try:
                response = self.send("GET", url, **kwargs)
                if response.status_code < 500 or pause is None:
                    return response
            except NoAnswer:
                if pause is None:
                    raise
            self.sleep(pause)
