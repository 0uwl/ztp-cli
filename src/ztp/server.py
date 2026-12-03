"""HTTP server: exact-path routing, streaming, logging, per-client state."""
from __future__ import annotations

import json
import re
import socketserver
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from string import Template
from typing import Dict, Optional, Set, Tuple
from urllib.parse import quote, urlsplit

from .files import CHUNK, Plan, ServedFile

MAX_EVENT_BYTES = 64 * 1024
MAX_LOG_BYTES = 1024 * 1024
SERIAL_RE = re.compile(r"[A-Za-z0-9]{1,32}")
ABORTS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
# Host header / --advertise value: hostname or IPv4 or [IPv6], optional port.
HOST_RE = re.compile(r"[A-Za-z0-9.\-]+(:\d+)?|\[[0-9A-Fa-f:.]+\](:\d+)?")

_print_lock = threading.Lock()


def log(msg: str, level: str = "INFO") -> None:
    with _print_lock:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level:<5} {msg}", flush=True)


def clean(s: str, limit: int = 200) -> str:
    """Make untrusted text safe for a one-line log entry."""
    return "".join(c if c.isprintable() else "?" for c in s)[:limit]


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


class SyslogHandler(socketserver.BaseRequestHandler):
    """One UDP syslog datagram from a device: print it, tagged with the serial if known."""

    server: "SyslogServer"

    def handle(self) -> None:
        ip = self.client_address[0]
        app = self.server.http.app
        msg = re.sub(r"^<\d+>", "", self.request[0].decode("utf-8", "replace")).strip()  # drop <PRI>
        if msg:
            log(f"{app.clients.who(ip) if app else ip}  SYSLOG {clean(msg, 1000)}")


class SyslogServer(socketserver.UDPServer):
    def __init__(self, addr: Tuple[str, int], http: "ZtpServer") -> None:
        super().__init__(addr, SyslogHandler)
        self.http = http


class ZtpServer(ThreadingHTTPServer):
    daemon_threads = True
    syslog: Optional[SyslogServer] = None  # class defaults: server_close() can run before __init__ ends
    _syslog_thread: Optional[threading.Thread] = None

    def __init__(self, addr: Tuple[str, int], app: Optional[App] = None) -> None:
        super().__init__(addr, Handler)
        self.app = app  # may be set after binding, once hashing is done
        try:  # same port number as HTTP, so no root is needed and one firewall port pair covers both
            self.syslog = SyslogServer((addr[0], self.server_address[1]), self)
        except OSError as e:
            log(f"syslog: cannot bind UDP {addr[0]}:{self.server_address[1]}: {e.strerror or e}; device syslog not shown", "WARN")

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if self.syslog and not self._syslog_thread:
            self._syslog_thread = threading.Thread(target=self.syslog.serve_forever, args=(0.1,), daemon=True)
            self._syslog_thread.start()
        super().serve_forever(poll_interval)

    def server_close(self) -> None:
        if self.syslog:
            if self._syslog_thread:
                self.syslog.shutdown()
            self.syslog.server_close()
        super().server_close()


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
        app = self.server.app
        method = "HEAD" if head else "GET"
        path = urlsplit(self.path).path
        shown = clean(self.path)
        t0 = time.monotonic()
        self._touch("contact")
        try:
            if path.startswith("/plan/"):
                self._plan(app, path[len("/plan/"):], head, shown)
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

    def _plan(self, app: App, serial: str, head: bool, shown: str) -> None:
        if not SERIAL_RE.fullmatch(serial):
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

    # -- POST|PUT /event, /log/<serial> ------------------------------------
    def _body(self, limit: int) -> bytes:
        n = int(self.headers.get("Content-Length", ""))
        if not 0 < n <= limit:
            raise ValueError("bad length")
        # We speak HTTP/1.0, so BaseHTTPRequestHandler never answers this; a client that
        # waits for it (IOS copy, apparently) gives up and we read nothing.
        if self.headers.get("Expect", "").lower() == "100-continue":
            self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            self.wfile.flush()
        body = self.rfile.read(n)
        if len(body) != n:
            raise ValueError(f"got {len(body)} of {n} bytes")
        return body

    def _what(self) -> str:
        """Request headers that matter when an upload is rejected, for the log."""
        h = self.headers
        te = h.get("Transfer-Encoding")
        return clean(f"type={h.get('Content-Type')} length={h.get('Content-Length')} expect={h.get('Expect')} te={te}")

    def do_POST(self) -> None:
        self.close_connection = True
        self._touch("contact")
        path = urlsplit(self.path).path
        try:
            if path == "/event":
                self._event()
            elif path.startswith("/log/") and SERIAL_RE.fullmatch(path[len("/log/"):]):
                self._log_upload(path[len("/log/"):])
            else:
                self._reply(404, b"not found\n")
                log(f"{self._who()}  {self.command} {clean(self.path)}  404", "WARN")
        except ABORTS:
            log(f"{self._who()}  {self.command} {clean(path)}  aborted", "WARN")

    def _event(self) -> None:
        ip = self.client_address[0]
        body = b""
        try:
            body = self._body(MAX_EVENT_BYTES)
            data = json.loads(body)
            if not isinstance(data, dict) or not isinstance(data.get("stage"), str):
                raise ValueError("need a JSON object with a string 'stage'")
        except ValueError as e:  # includes JSONDecodeError and UnicodeDecodeError
            self._reply(400, b"bad event\n")
            log(f"{self._who()}  {self.command} /event  400  {clean(str(e))}  {self._what()} body={clean(repr(body[:80]))}", "WARN")
            return
        msg = clean(str(data.get("message", "")))
        if isinstance(data.get("serial"), str) and data["serial"] != "unknown":
            f = [clean(str(data.get(k, "?"))) for k in ("serial", "model", "version")]
            if self.server.app.clients.register(ip, *f):
                log(f"{ip}  DEVICE registered serial={f[0]} model={f[1]} version={f[2]}")
        log(f"{self._who()}  EVENT stage={clean(data['stage'])} msg={json.dumps(msg)}")
        self._reply(200, b"ok\n")

    def _log_upload(self, serial: str) -> None:
        """The device script's own log, in pieces; printed to our log, one line each."""
        try:
            text = self._body(MAX_LOG_BYTES).decode("utf-8", "replace")
        except ValueError as e:
            self._reply(400, b"bad log\n")
            log(f"{self._who()}  {self.command} /log  400  {clean(str(e))}  {self._what()}", "WARN")
            return
        for line in text.splitlines():
            if line.strip():
                log(f"{serial}  DEVLOG {clean(line)}")
        self._reply(200, b"ok\n")

    do_PUT = do_POST  # IOS `copy flash:x http://...` uploads with PUT
