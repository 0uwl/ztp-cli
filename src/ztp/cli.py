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
from .files import MD5_RE, Plan, ServedFile, is_safe_name, parse_version, read_devices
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
    p.add_argument("--image", default=os.environ.get("ZTP_IMAGE") or None, type=Path, metavar="PATH",
                   help="software image to serve (default: $ZTP_IMAGE)")
    p.add_argument("--md5", metavar="HEX",
                   help="expected MD5 of --image from Cisco's download page; startup fails if the file differs "
                        "(default: computed from the file, which cannot catch a corrupt download)")
    p.add_argument("--config", default=os.environ.get("ZTP_CONFIG") or None, type=Path, metavar="PATH",
                   help="IOS CLI config to serve (default: $ZTP_CONFIG)")
    p.add_argument("--devices", type=Path, metavar="CSV",
                   help="per-device files: lines of serial,image[,md5[,config]] (relative paths are relative to the CSV). "
                        "A missing config skips the config step")
    p.add_argument("--exclusive", action="store_true",
                   help="with --devices: refuse serials that are not in the CSV (default: they get --image/--config)")
    p.add_argument("--bind", default="0.0.0.0", metavar="ADDR", help="bind address (default: 0.0.0.0)")
    p.add_argument("--port", default=8080, type=int, metavar="N", help="port (default: 8080)")
    p.add_argument("--version-override", metavar="STR", help="target version (default: parsed from image filename)")
    p.add_argument("--advertise", metavar="HOST[:PORT]", help="server address embedded in the device script (default: request Host header)")
    p.add_argument("--version", action="version", version=f"ztp {__version__}")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.exclusive and not args.devices:
        parser.error("--exclusive needs --devices")
    if not args.devices and not (args.image or args.config):
        parser.error("--image or --config (or --devices) is required")

    if args.md5 and not (args.image and MD5_RE.fullmatch(args.md5)):
        parser.error("--md5 needs --image and must be 32 hex digits")
    rows = {}
    if args.devices:
        try:
            rows = read_devices(args.devices)
        except (OSError, ValueError) as e:
            return _fail(str(e))
        if not rows:
            return _fail(f"{args.devices}: no devices listed")
    paths = [p for p in (args.image, args.config) if p] + [p for r in rows.values() for p in (r[0], r[2]) if p]
    for path in dict.fromkeys(paths):
        if not path.is_file():
            return _fail(f"{path}: not a file")
        if not os.access(path, os.R_OK):
            return _fail(f"{path}: not readable")
        if not is_safe_name(path.name):
            return _fail(f"{path.name}: filename may only contain letters, digits, '.', '_', '+', '-'")
    if not 0 <= args.port <= 65535:
        return _fail("--port must be 0-65535")
    if args.advertise and not HOST_RE.fullmatch(args.advertise):
        return _fail("--advertise must look like HOST or HOST:PORT")

    # Without a target version the device would reinstall after every reload.
    versions = {}
    for path in dict.fromkeys(p for p in [args.image, *(r[0] for r in rows.values())] if p):
        v = (args.version_override if path == args.image else None) or parse_version(path.name)
        if not v:
            return _fail(f"cannot parse a version from '{path.name}'" + ("; pass --version-override" if path == args.image else ""))
        versions[path] = v

    try:  # bind before hashing so a busy port fails fast
        server = ZtpServer((args.bind, args.port))
    except OSError as e:
        return _fail(f"cannot bind {args.bind}:{args.port}: {e.strerror or e}")

    port = server.server_address[1]
    print(f"ztp {__version__}")
    print("hashing files...", flush=True)
    cache = {}
    try:
        for path in dict.fromkeys(paths):
            cache[path] = ServedFile.from_path(path)
        expected = [(args.image, args.md5)] + [(i, m) for i, m, _ in rows.values()]
        for path, md5 in expected:
            if md5 and cache[path].md5 != md5.lower():
                raise ValueError(f"{path}: MD5 is {cache[path].md5} but {md5.lower()} was supplied; the file is corrupt or the wrong one")
        default = None
        if args.image or args.config:
            default = Plan(args.image and cache[args.image], args.config and cache[args.config], args.image and versions[args.image])
        devices = {s: Plan(cache[i], c and cache[c], versions[i]) for s, (i, _, c) in rows.items()}
        server.app = App(default, args.advertise, devices, args.exclusive)
    except (OSError, ValueError) as e:
        server.server_close()
        return _fail(str(e))

    for label, f in [(k, cache[v]) for k, v in (("image", args.image), ("config", args.config)) if v]:
        print(f"{label}: {f.name}  {fmt_size(f.size)} ({f.size} bytes)\n  md5    {f.md5}\n  sha256 {f.sha256}")
    if args.md5 or any(m for _, m, _ in rows.values()):
        print("supplied MD5 checksums match the image files")
    if default and default.version:
        print(f"target version: {default.version}")
    for serial, plan in devices.items():
        print(f"device {serial}: image {plan.image.name} ({plan.version}), config {plan.config.name if plan.config else 'none (skipped)'}")
    if args.devices:
        others = "refused (--exclusive)" if args.exclusive else "get the --image/--config defaults" if default else "refused (no defaults)"
        print("other serials: " + others)
    if args.bind == "0.0.0.0":
        print(f"listening on 0.0.0.0:{port} (all interfaces)")
        ips = local_ipv4s()
        print(f"point DHCP option 67 at: http://<laptop-ip>:{port}/ztp.py" + (f"   (local IPv4: {', '.join(ips)})" if ips else ""))
    else:
        print(f"listening on {args.bind}:{port}")
        print(f"point DHCP option 67 at: http://{args.bind}:{port}/ztp.py")
    if server.syslog:
        print(f"device syslog: UDP {args.bind}:{port} (the script points the switch at it)")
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
