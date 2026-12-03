"""HTTP server: exact-path routing, streaming, logging, per-client state."""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from string import Template
from typing import Dict, Optional, Set, Tuple
from urllib.parse import parse_qs, quote, urlsplit

from .files import CHUNK, Plan, ServedFile

MAX_EVENT_BYTES = 64 * 1024
ABORTS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
# Host header / --advertise value: hostname or IPv4 or [IPv6], optional port.
HOST_RE = re.compile(r"[A-Za-z0-9.\-]+(:\d+)?|\[[0-9A-Fa-f:.]+\](:\d+)?")

_print_lock = threading.Lock()


def log(msg: str, level: str = "INFO") -> None:
    with _print_lock:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level:<5} {msg}", flush=True)


def clean(s: str) -> str:
    """Make untrusted text safe for a one-line log entry."""
    return "".join(c if c.isprintable() else "?" for c in s)[:200]


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    raise AssertionError  # unreachable


class Clients:
    """In-memory, thread-safe record of what each client IP has done."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: Dict[str, Set[str]] = {}
        self._devices: Dict[str, Dict[str, str]] = {}  # ip -> serial/model/version

    def mark(self, ip: str, key: str) -> Tuple[bool, bool]:
        """Record a milestone. Returns (first_contact, first_time_for_key)."""
        with self._lock:
            first = ip not in self._seen
            keys = self._seen.setdefault(ip, set())
            new = key not in keys
            keys.add(key)
            return first, new


    def register(self, ip: str, serial: str, model: str, version: str) -> bool:
        """Remember a device by IP. Returns True if it is new or changed."""
        info = {"serial": serial, "model": model, "version": version}
        with self._lock:
            changed = self._devices.get(ip) != info
            self._devices[ip] = info
            return changed

    def who(self, ip: str) -> str:
        """Serial if the device at `ip` has reported in, else the IP."""
        with self._lock:
            return self._devices.get(ip, {}).get("serial", ip)


@dataclass
class App:
    default: Optional[Plan] = None  # for serials not in `devices`
    advertise: Optional[str] = None
    devices: Dict[str, Plan] = field(default_factory=dict)  # serial (upper case) -> plan
    exclusive: bool = False  # refuse serials not in `devices`
    clients: Clients = field(default_factory=Clients)
    routes: Dict[str, Tuple[str, Optional[ServedFile]]] = field(init=False)

    def __post_init__(self) -> None:
        self.routes = {"/ztp.py": ("script", None)}
        for plan in [self.default, *self.devices.values()]:
            for kind, sf in (("image", plan and plan.image), ("config", plan and plan.config)):
                if sf is None:
                    continue
                key = f"/{kind}/{quote(sf.name)}"
                if key in self.routes and self.routes[key][1] != sf:
                    raise ValueError(f"two different {kind} files are named {sf.name}")
                self.routes[key] = (kind, sf)

    def plan_for(self, serial: str) -> Optional[Plan]:
        return self.devices.get(serial.upper()) or (None if self.exclusive else self.default)


def _template() -> str:
    # importlib.resources keeps this working from inside the zipapp.
    return files("ztp").joinpath("templates").joinpath("device_script.py.tmpl").read_text(encoding="utf-8")


def render_script(app: App, host: str) -> str:
    return Template(_template()).substitute(server=json.dumps(f"http://{host}"))  # JSON string == Python literal


class ZtpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr: Tuple[str, int], app: Optional[App] = None) -> None:
        super().__init__(addr, Handler)
        self.app = app  # may be set after binding, once hashing is done


class Handler(BaseHTTPRequestHandler):
    server: ZtpServer
    server_version = "ztp"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # we log ourselves, to stdout

    # -- helpers ---------------------------------------------------------
    def _reply(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8", head: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _who(self) -> str:
        return self.server.app.clients.who(self.client_address[0])

    def _touch(self, key: str) -> bool:
        """Log first contact; return True the first time this client hits `key`."""
        ip = self.client_address[0]
        first, new = self.server.app.clients.mark(ip, key)
        if first:
            log(f"{self._who()}  first contact")
        return new

    # -- GET / HEAD ------------------------------------------------------
    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)

    def _serve(self, head: bool) -> None:
        app, ip = self.server.app, self.client_address[0]
        method = "HEAD" if head else "GET"
        path = urlsplit(self.path).path
        shown = clean(self.path)
        t0 = time.monotonic()
        self._touch("contact")
        try:
            if path == "/plan":
                self._plan(app, head, shown)
                return
            route = app.routes.get(path)
            if route is None:
                self._reply(404, b"not found\n", head=head)
                log(f"{self._who()}  {method} {shown}  404", "WARN")
                return
            kind, sf = route
            if sf is not None:
                self._send_file(kind, sf, head, shown)
                return
            host = app.advertise or self.headers.get("Host")
            if not host:
                host = "%s:%d" % self.connection.getsockname()[:2]
            if not HOST_RE.fullmatch(host):
                self._reply(400, b"bad Host header\n", head=head)
                log(f"{self._who()}  {method} {shown}  400  bad Host header", "WARN")
                return
            body = render_script(app, host).encode()
            self._reply(200, body, "text/x-python; charset=utf-8", head)
            log(f"{self._who()}  {method} {shown}  200  {fmt_size(len(body))}  {time.monotonic() - t0:.2f}s")
            if not head and self._touch("script"):
                log(f"{self._who()}  STATE script fetched (server address {host})")
        except ABORTS:
            self.close_connection = True
            log(f"{self._who()}  {method} {shown}  aborted", "WARN")

    def _plan(self, app: App, head: bool, shown: str) -> None:
        serial = parse_qs(urlsplit(self.path).query).get("serial", [""])[0]
        if not re.fullmatch(r"[A-Za-z0-9]{1,32}", serial):
            self._reply(400, b"bad serial\n", head=head)
            log(f"{self._who()}  GET {shown}  400", "WARN")
            return
        plan = app.plan_for(serial)
        if plan is None:
            self._reply(404, b"no plan for this serial\n", head=head)
            log(f"{self._who()}  GET {shown}  404  serial not in device list", "WARN")
            return
        self._reply(200, json.dumps(plan.as_json()).encode(), "application/json", head)
        img, cfg = plan.image and plan.image.name, plan.config and plan.config.name
        log(f"{self._who()}  PLAN image={img} config={cfg}")

    def _send_file(self, kind: str, sf: ServedFile, head: bool, shown: str) -> None:
        ip = self.client_address[0]
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(sf.size))
        self.end_headers()
        if head:
            log(f"{self._who()}  HEAD {shown}  200")
            return
        if kind == "image":
            log(f"{self._who()}  GET {shown}  200  started, {fmt_size(sf.size)}")
        t0, sent = time.monotonic(), 0
        try:
            with open(sf.path, "rb") as f:
                while chunk := f.read(CHUNK):
                    self.wfile.write(chunk)
                    sent += len(chunk)
        except ABORTS:
            self.close_connection = True
            log(f"{self._who()}  GET {shown}  aborted by client after {fmt_size(sent)} of {fmt_size(sf.size)}", "WARN")
            return
        dt = max(time.monotonic() - t0, 1e-6)
        if sent != sf.size:  # file changed on disk while serving
            self.close_connection = True
            log(f"{self._who()}  GET {shown}  short read, {sent} of {sf.size} bytes", "ERROR")
            return
        log(f"{self._who()}  GET {shown}  200  complete, {fmt_size(sent)} in {dt:.0f}s ({sent / dt / 1e6:.0f} MB/s)")
        if self._touch(kind):
            log(f"{self._who()}  STATE {kind} fetched")

    # -- POST /event -----------------------------------------------------
    def do_POST(self) -> None:
        ip = self.client_address[0]
        self.close_connection = True
        self._touch("contact")
        try:
            if urlsplit(self.path).path != "/event":
                self._reply(404, b"not found\n")
                log(f"{self._who()}  POST {clean(self.path)}  404", "WARN")
                return
            try:
                n = int(self.headers.get("Content-Length", ""))
                if not 0 < n <= MAX_EVENT_BYTES:
                    raise ValueError("bad length")
                data = json.loads(self.rfile.read(n))
                if not isinstance(data, dict) or not isinstance(data.get("stage"), str):
                    raise ValueError("need a JSON object with a string 'stage'")
            except ValueError as e:  # includes JSONDecodeError and UnicodeDecodeError
                self._reply(400, b"bad event\n")
                log(f"{self._who()}  POST /event  400  {clean(str(e))}", "WARN")
                return
            msg = clean(str(data.get("message", "")))
            if isinstance(data.get("serial"), str) and data["serial"] != "unknown":
                f = [clean(str(data.get(k, "?"))) for k in ("serial", "model", "version")]
                if self.server.app.clients.register(ip, *f):
                    log(f"{ip}  DEVICE registered serial={f[0]} model={f[1]} version={f[2]}")
            log(f"{self._who()}  EVENT stage={clean(data['stage'])} msg={json.dumps(msg)}")
            self._reply(200, b"ok\n")
        except ABORTS:
            log(f"{self._who()}  POST /event  aborted", "WARN")
