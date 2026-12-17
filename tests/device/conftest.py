"""Build the Go binary once, run it, and hand the served device script to the tests."""
import hashlib
import json
import queue
import re
import subprocess
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
IMAGE_NAME = "cat9k_iosxe.17.09.04a.SPA.bin"


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("bin") / "ztp"
    subprocess.run(["go", "build", "-o", str(out), "./cmd/ztp"], cwd=ROOT, check=True)
    return out


@pytest.fixture(scope="session")
def server(binary, tmp_path_factory):
    d = tmp_path_factory.mktemp("files")
    img, cfg = d / IMAGE_NAME, d / "day0.cfg"
    img.write_bytes(b"i" * 5000)
    cfg.write_text("hostname x\n")
    proc = subprocess.Popen([str(binary), "--image", str(img), "--config", str(cfg), "--bind", "127.0.0.1", "--port", "0"],
                            stdout=subprocess.PIPE, text=True)
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
    port = None
    while port is None:
        line = lines.get(timeout=30)
        m = re.match(r"listening on 127\.0\.0\.1:(\d+)", line)
        port = m and int(m.group(1))
    yield SimpleNamespace(port=port, image=img, config=cfg, image_md5=hashlib.md5(img.read_bytes()).hexdigest())
    proc.terminate()
    assert proc.wait(timeout=10) == 0  # SIGTERM is a clean stop


def get(server, path, host=None):
    req = urllib.request.Request(f"http://127.0.0.1:{server.port}{path}", headers={"Host": host} if host else {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode()


@pytest.fixture(scope="session")
def script(server):
    """The device script as served, with the server address set to an unreachable 127.0.0.1:1."""
    return get(server, "/ztp.py", host="127.0.0.1:1")


@pytest.fixture(scope="session")
def default_plan(server):
    return json.loads(get(server, "/plan?serial=FCW1234ABCD"))
