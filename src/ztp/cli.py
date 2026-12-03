"""Command line entry point: argument parsing, startup validation, banner."""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .files import ServedFile, is_safe_name, parse_version
from .server import HOST_RE, App, ZtpServer, fmt_size, log


def _fail(msg: str) -> int:
    print(f"ztp: error: {msg}", file=sys.stderr)
    return 1


def local_ipv4s() -> List[str]:
    """Best-effort list of local IPv4 addresses. Never raises."""
    found: List[str] = []
    try:
        if shutil.which("ip"):
            out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
            for line in out.splitlines():
                parts = line.split()
                if "inet" in parts:
                    found.append(parts[parts.index("inet") + 1].split("/")[0])
        else:
            found += socket.gethostbyname_ex(socket.gethostname())[2]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return [ip for ip in dict.fromkeys(found) if not ip.startswith("127.")]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ztp", description="HTTP side of Zero Touch Provisioning for Cisco Catalyst (IOS XE).")
    p.add_argument("--image", default=os.environ.get("ZTP_IMAGE") or None, type=Path, metavar="PATH", help="software image to serve (default: $ZTP_IMAGE)")
    p.add_argument("--config", default=os.environ.get("ZTP_CONFIG") or None, type=Path, metavar="PATH", help="IOS CLI config to serve (default: $ZTP_CONFIG)")
    p.add_argument("--bind", default="0.0.0.0", metavar="ADDR", help="bind address (default: 0.0.0.0)")
    p.add_argument("--port", default=8080, type=int, metavar="N", help="port (default: 8080)")
    p.add_argument("--version-override", metavar="STR", help="target version (default: parsed from image filename)")
    p.add_argument("--advertise", metavar="HOST[:PORT]", help="server address embedded in the device script (default: request Host header)")
    p.add_argument("--version", action="version", version=f"ztp {__version__}")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for label in ("image", "config"):
        if getattr(args, label) is None:
            parser.error(f"--{label} or ZTP_{label.upper()} is required")

    for label, path in (("image", args.image), ("config", args.config)):
        if not path.is_file():
            return _fail(f"--{label} {path}: not a file")
        if not os.access(path, os.R_OK):
            return _fail(f"--{label} {path}: not readable")
        if not is_safe_name(path.name):
            return _fail(f"--{label} {path.name}: filename may only contain letters, digits, '.', '_', '+', '-'")
    if not 0 <= args.port <= 65535:
        return _fail("--port must be 0-65535")
    if args.advertise and not HOST_RE.fullmatch(args.advertise):
        return _fail("--advertise must look like HOST or HOST:PORT")

    # Without a target version the device would reinstall after every reload.
    version = args.version_override or parse_version(args.image.name)
    if not version:
        return _fail(f"cannot parse a version from '{args.image.name}'; pass --version-override")

    try:  # bind before hashing so a busy port fails fast
        server = ZtpServer((args.bind, args.port))
    except OSError as e:
        return _fail(f"cannot bind {args.bind}:{args.port}: {e.strerror or e}")

    port = server.server_address[1]
    print(f"ztp {__version__}")
    print("hashing files...", flush=True)
    try:
        image, config = ServedFile.from_path(args.image), ServedFile.from_path(args.config)
    except OSError as e:
        server.server_close()
        return _fail(str(e))
    server.app = App(image, config, version, args.advertise)

    print(f"target version: {version}")
    for label, f in (("image", image), ("config", config)):
        print(f"{label}: {f.name}  {fmt_size(f.size)} ({f.size} bytes)\n  md5    {f.md5}\n  sha256 {f.sha256}")
    if args.bind == "0.0.0.0":
        print(f"listening on 0.0.0.0:{port} (all interfaces)")
        ips = local_ipv4s()
        print(f"point DHCP option 67 at: http://<laptop-ip>:{port}/ztp.py" + (f"   (local IPv4: {', '.join(ips)})" if ips else ""))
    else:
        print(f"listening on {args.bind}:{port}")
        print(f"point DHCP option 67 at: http://{args.bind}:{port}/ztp.py")
    print("Ctrl-C to stop.", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
