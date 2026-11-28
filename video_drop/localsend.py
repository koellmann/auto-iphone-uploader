"""A LocalSend (protocol v2) receiver, so the iPhone's LocalSend app can send files to this PC over Wi-Fi.

This is the one place the app listens beyond 127.0.0.1, and only while the owner has it switched on
(SECURITY.md says what it accepts). Every transfer needs the owner's Accept in the editor, only
private-network addresses are served, and one session runs at a time. Files go to one folder as
``<name>.part`` and are renamed when complete; nothing is added to the queue by itself.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import shutil
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.request
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

from .phone_files import safe_filename, unique_path

PORT = 53317
GROUP = "224.0.0.167"
API = "/api/localsend/v2"
VERSION = "2.1"
ALIAS = "Auto iPhone Uploader"
DECISION_SECONDS = 60.0
SESSION_IDLE_SECONDS = 15 * 60
PREPARES_PER_MINUTE = 10
RESERVE_BYTES = 1024 ** 3
CHUNK = 1024 * 1024
MAX_BODY = 1024 * 1024
MAX_FILES = 2000
RECENT = 20
PRIVATE_NETWORKS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "fc00::/7", "fe80::/10")]


def is_private_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in network for network in PRIVATE_NETWORKS)


def free_bytes(folder: Path) -> int:
    probe = Path(folder)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


class Refusal(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Receiver:
    def __init__(self, folder: Path, *, port: int = PORT, bind: str = "0.0.0.0",
                 is_private: Callable[[str], bool] = is_private_address,
                 free: Callable[[Path], int] = free_bytes, decision_seconds: float = DECISION_SECONDS,
                 multicast: bool = True):
        self.folder, self.port, self.bind = Path(folder), port, bind
        self.is_private, self.free, self.decision_seconds, self.multicast = is_private, free, decision_seconds, multicast
        self.fingerprint = secrets.token_hex(16)
        self.lock = threading.RLock()
        self.pending: dict | None = None
        self.session: dict | None = None
        self.recent: deque = deque(maxlen=RECENT)
        self.attempts: dict[str, deque] = defaultdict(deque)
        self.error = ""
        self.server: ThreadingHTTPServer | None = None
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []

    def info(self) -> dict:
        return {"alias": ALIAS, "version": VERSION, "deviceModel": "Windows", "deviceType": "desktop",
                "fingerprint": self.fingerprint, "download": False}

    def announcement(self, announce: bool) -> dict:
        return {**self.info(), "port": self.port, "protocol": "http", "announce": announce}

    # ---- switching on and off ----

    def start(self) -> None:
        if self.server is not None:
            return
        try:
            server = ThreadingHTTPServer((self.bind, self.port), handler_for(self))
        except OSError as exc:
            self.error = f"Could not listen on port {self.port}: {exc.strerror or exc}"
            return
        self.error = ""
        self.port = server.server_port
        self.server = server
        self.stop_event.clear()
        self._spawn(lambda: server.serve_forever(poll_interval=0.1), "video-drop-localsend")
        if self.multicast:
            self._spawn(self._listen_multicast, "video-drop-localsend-announce")

    def stop(self) -> None:
        server, self.server = self.server, None
        if server is None:
            return
        self.stop_event.set()
        server.shutdown()
        server.server_close()
        for thread in self.threads:
            thread.join(timeout=3)
        self.threads.clear()
        with self.lock:
            if self.pending:
                self.pending["decision"] = False
                self.pending["event"].set()
            self._end_session()

    def _spawn(self, target: Callable[[], None], name: str) -> None:
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        self.threads.append(thread)

    # ---- sessions ----

    def _end_session(self) -> None:
        session, self.session = self.session, None
        if session:
            session["cancelled"] = True
            for item in session["files"].values():
                if not item["done"] and item.get("part"):
                    Path(item["part"]).unlink(missing_ok=True)

    def _expire(self) -> None:
        if self.session and time.monotonic() - self.session["touched"] > SESSION_IDLE_SECONDS:
            self._end_session()

    def _limit(self, ip: str) -> None:
        now = time.monotonic()
        window = self.attempts[ip]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= PREPARES_PER_MINUTE:
            raise Refusal(429, "Too many requests")
        window.append(now)

    def prepare(self, ip: str, body: object) -> tuple[int, dict]:
        with self.lock:
            self._limit(ip)
        if not isinstance(body, dict) or not isinstance(body.get("info"), dict) or not isinstance(body.get("files"), dict):
            raise Refusal(400, "Invalid body")
        files = {}
        for key, item in body["files"].items():
            if (not isinstance(item, dict) or not isinstance(key, str) or not isinstance(item.get("fileName"), str)
                    or isinstance(item.get("size"), bool) or not isinstance(item.get("size"), int) or item["size"] < 0
                    or not isinstance(item.get("sha256", ""), str)):
                raise Refusal(400, "Invalid body")
            files[key] = {"name": safe_filename(item["fileName"]), "size": item["size"],
                          "sha256": (item.get("sha256") or "").lower()}
        if len(files) > MAX_FILES:
            raise Refusal(400, "Too many files")
        if not files:
            raise Refusal(204, "")
        total = sum(f["size"] for f in files.values())
        if total > self.free(self.folder) - RESERVE_BYTES:
            raise Refusal(403, "Not enough free space on this PC")
        sender = body["info"]
        request = {"id": secrets.token_urlsafe(16), "event": threading.Event(), "decision": False, "ip": ip,
                   "alias": str(sender.get("alias", ""))[:60], "deviceModel": str(sender.get("deviceModel") or "")[:60],
                   "files": [{"name": f["name"], "size": f["size"]} for f in files.values()]}
        with self.lock:
            self._expire()
            if self.pending or self.session:
                raise Refusal(409, "Blocked by another session")
            self.pending = request
        request["event"].wait(self.decision_seconds)
        with self.lock:
            self.pending = None
            if not request["decision"] or self.server is None:
                raise Refusal(403, "Rejected")
            session = {"id": request["id"], "ip": ip, "alias": request["alias"], "cancelled": False,
                       "touched": time.monotonic(), "files": {}}
            for key, f in files.items():
                session["files"][key] = {**f, "token": secrets.token_urlsafe(32), "done": False, "busy": False,
                                         "received": 0, "part": ""}
            self.session = session
        return 200, {"sessionId": session["id"],
                     "files": {key: item["token"] for key, item in session["files"].items()}}

    def decide(self, session_id: str, accept: bool) -> None:
        with self.lock:
            if not self.pending or self.pending["id"] != session_id:
                raise ValueError("That request is gone")
            self.pending["decision"] = bool(accept)
            self.pending["event"].set()

    def upload(self, ip: str, query: dict, length: int | None, read: Callable[[int], bytes]) -> None:
        session_id, file_id, token = (query.get(k, [""])[0] for k in ("sessionId", "fileId", "token"))
        if not (session_id and file_id and token):
            raise Refusal(400, "Missing parameters")
        with self.lock:
            session = self.session
            item = session["files"].get(file_id) if session and session["id"] == session_id else None
            if item is None or session["ip"] != ip or not hmac.compare_digest(item["token"], token):
                raise Refusal(403, "Invalid token or IP")
            if item["done"] or item["busy"]:
                raise Refusal(409, "Blocked by another session")
            if length != item["size"]:
                raise Refusal(400, "The body does not match the declared size")
            self.folder.mkdir(parents=True, exist_ok=True)
            final = unique_path(self.folder, item["name"])
            part = final.with_name(final.name + ".part")
            part.touch(exist_ok=False)
            item.update(busy=True, part=str(part), received=0)
            session["touched"] = time.monotonic()
        digest = hashlib.sha256()
        try:
            with open(part, "wb") as out:
                while item["received"] < item["size"]:
                    if session["cancelled"]:
                        raise Refusal(409, "Cancelled")
                    chunk = read(min(CHUNK, item["size"] - item["received"]))
                    if not chunk:
                        raise Refusal(400, "The upload ended early")
                    out.write(chunk)
                    digest.update(chunk)
                    item["received"] += len(chunk)
            if item["sha256"] and not hmac.compare_digest(item["sha256"], digest.hexdigest()):
                raise Refusal(422, "The file does not match its checksum")
            part.rename(final)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        finally:
            item["busy"] = False
        with self.lock:
            item["done"] = True
            session["touched"] = time.monotonic()
            self.recent.appendleft({"name": final.name, "path": str(final), "size": item["size"],
                                    "alias": session["alias"], "at": time.time()})
            if self.session is session and all(f["done"] for f in session["files"].values()):
                self.session = None

    def cancel(self, ip: str, session_id: str) -> None:
        with self.lock:
            if self.session and self.session["id"] == session_id:
                if self.session["ip"] != ip:
                    raise Refusal(403, "Invalid token or IP")
                self._end_session()

    def status(self) -> dict:
        with self.lock:
            session = self.session
            pending = self.pending
            return {
                "listening": self.server is not None, "error": self.error, "port": self.port,
                "pending": {"sessionId": pending["id"], "alias": pending["alias"],
                            "deviceModel": pending["deviceModel"], "files": pending["files"]} if pending else None,
                "session": {"alias": session["alias"], "files": [
                    {"name": f["name"], "size": f["size"], "received": f["received"], "done": f["done"]}
                    for f in session["files"].values()]} if session else None,
                "recent": list(self.recent)}

    # ---- discovery ----

    def _listen_multicast(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", PORT))
            for address in _local_addresses():
                try:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                    struct.pack("4s4s", socket.inet_aton(GROUP), socket.inet_aton(address)))
                except OSError:
                    continue
            sock.settimeout(1.0)
        except OSError as exc:
            print(f"LocalSend discovery is off: {exc}", file=sys.stderr, flush=True)
            return
        with sock:
            self._multicast(sock, True)
            while not self.stop_event.is_set():
                try:
                    data, (ip, _) = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._on_announcement(sock, ip, data)

    def _multicast(self, sock: socket.socket, announce: bool) -> None:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            sock.sendto(json.dumps(self.announcement(announce)).encode(), (GROUP, PORT))
        except OSError:
            pass

    def _on_announcement(self, sock: socket.socket, ip: str, data: bytes) -> None:
        try:
            peer = json.loads(data)
        except ValueError:
            return
        if (not isinstance(peer, dict) or peer.get("announce") is not True or peer.get("fingerprint") == self.fingerprint
                or not self.is_private(ip)):
            return
        port, protocol = peer.get("port"), peer.get("protocol")
        if isinstance(port, int) and protocol in ("http", "https"):
            threading.Thread(target=self._reply, args=(sock, ip, port, protocol), daemon=True).start()

    def _reply(self, sock: socket.socket, ip: str, port: int, protocol: str) -> None:
        """Answer a peer's announcement with a direct register call; multicast ours when that fails."""
        host = f"[{ip}]" if ":" in ip else ip
        request = urllib.request.Request(f"{protocol}://{host}:{port}{API}/register",
                                         data=json.dumps(self.announcement(True)).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        context = ssl._create_unverified_context() if protocol == "https" else None  # LocalSend uses self-signed certificates
        try:
            with urllib.request.urlopen(request, timeout=3, context=context):
                return
        except (OSError, ValueError):
            self._multicast(sock, False)


def _local_addresses() -> list[str]:
    try:
        found = [a for a in socket.gethostbyname_ex(socket.gethostname())[2] if not a.startswith("127.")]
    except OSError:
        found = []
    return found or ["0.0.0.0"]


def handler_for(receiver: Receiver) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def _send(self, status: int, data: dict | None = None) -> None:
            body = json.dumps(data).encode() if data is not None else b""
            self.send_response(status)
            if data is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json_body(self) -> object:
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= MAX_BODY:
                    raise ValueError
                return json.loads(self.rfile.read(size))
            except ValueError as exc:
                raise Refusal(400, "Invalid body") from exc

        def _route(self) -> None:
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            ip = self.client_address[0]
            try:
                if not receiver.is_private(ip):
                    raise Refusal(403, "Only devices on the local network are served")
                method, path = self.command, parts.path
                if method == "GET" and path == f"{API}/info":
                    self._send(200, receiver.info())
                elif method == "POST" and path == f"{API}/register":
                    self._json_body()
                    self._send(200, receiver.info())
                elif method == "POST" and path == f"{API}/prepare-upload":
                    status, data = receiver.prepare(ip, self._json_body())
                    self._send(status, data)
                elif method == "POST" and path == f"{API}/upload":
                    length = self.headers.get("Content-Length", "")
                    receiver.upload(ip, query, int(length) if length.isdigit() else None, self.rfile.read)
                    self._send(200)
                elif method == "POST" and path == f"{API}/cancel":
                    receiver.cancel(ip, query.get("sessionId", [""])[0])
                    self._send(200)
                else:
                    self._send(404, {"message": "Not found"})
            except Refusal as refusal:
                self._send(refusal.status, {"message": refusal.message} if refusal.message else None)
            except OSError:
                self._send(500, {"message": "Could not save the file"})

        do_GET = do_POST = _route

    return Handler
