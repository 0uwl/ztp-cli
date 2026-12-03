import http.client
import json
import socket
import struct
import sys
import threading
import time
import types

import pytest
from conftest import IMAGE_NAME

from ztp.files import Plan, ServedFile
from ztp.server import App


def req(s, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", s.port, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r, data


def wait_for(capsys, text, timeout=5):
    out = ""
    end = time.time() + timeout
    while time.time() < end:
        out += capsys.readouterr().out
        if text in out:
            return out
        time.sleep(0.05)
    raise AssertionError(f"{text!r} not in log:\n{out}")


def test_script_rendered(served):
    r, body = req(served, "GET", "/ztp.py")
    assert r.status == 200
    text = body.decode()
    compile(text, "ztp.py", "exec")
    assert f"127.0.0.1:{served.port}" in text
    

def test_script_host_header_and_bad_host(served):
    _, body = req(served, "GET", "/ztp.py", headers={"Host": "10.1.2.3:9000"})
    assert b"http://10.1.2.3:9000" in body
    r, _ = req(served, "GET", "/ztp.py", headers={"Host": 'x"; import os #'})
    assert r.status == 400


def test_advertise_overrides_host(served):
    served.app.advertise = "192.0.2.9:80"
    _, body = req(served, "GET", "/ztp.py", headers={"Host": "10.1.2.3:9000"})
    assert b"http://192.0.2.9:80" in body


def test_image_streamed(served, capsys):
    r, body = req(served, "GET", f"/image/{IMAGE_NAME}")
    assert r.status == 200
    assert int(r.getheader("Content-Length")) == len(body) == served.image.stat().st_size
    assert body == served.image.read_bytes()
    out = wait_for(capsys, "complete")
    assert "started" in out


def test_config_and_head(served):
    r, body = req(served, "GET", "/config/day0.cfg")
    assert r.status == 200 and body == b"hostname ztp-test\n"
    r, body = req(served, "HEAD", "/config/day0.cfg")
    assert r.status == 200 and body == b"" and r.getheader("Content-Length") == "18"


@pytest.mark.parametrize("path", [
    "/", "/image/", "/image", "/nope", "/image/../../etc/passwd", "/image/%2e%2e/%2e%2e/etc/passwd",
    "/image/..%2f..%2fetc%2fpasswd", "/config/../day0.cfg", "//etc/passwd", "/image/other.bin",
])
def test_404(served, path):
    c = http.client.HTTPConnection("127.0.0.1", served.port, timeout=5)
    c.putrequest("GET", path, skip_host=False)
    c.endheaders()
    assert c.getresponse().status == 404


def test_concurrent_downloads(served):
    results = []

    def get():
        _, body = req(served, "GET", f"/image/{IMAGE_NAME}")
        results.append(body == served.image.read_bytes())

    ts = [threading.Thread(target=get) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results == [True] * 4


def test_aborted_transfer_logged_and_server_survives(served, capsys):
    s = socket.create_connection(("127.0.0.1", served.port))
    s.sendall(f"GET /image/{IMAGE_NAME} HTTP/1.0\r\n\r\n".encode())
    s.recv(1024)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close with RST
    s.close()
    wait_for(capsys, "aborted by client")
    r, _ = req(served, "GET", "/config/day0.cfg")
    assert r.status == 200


def test_event_ok(served, capsys):
    body = json.dumps({"serial": "FCW1234ABCD", "stage": "config_applied", "message": "hi"})
    r, _ = req(served, "POST", "/event", body, {"Content-Type": "application/json"})
    assert r.status == 200
    out = wait_for(capsys, "EVENT")
    assert "FCW1234ABCD  EVENT stage=config_applied" in out


def test_device_registered_and_serial_in_logs(served, capsys):
    body = json.dumps({"serial": "FCW1", "stage": "started", "model": "C9300", "version": "17.9.4a"})
    req(served, "POST", "/event", body)
    out = wait_for(capsys, "DEVICE registered serial=FCW1 model=C9300 version=17.9.4a")
    assert served.app.clients.who("127.0.0.1") == "FCW1"
    req(served, "GET", "/config/day0.cfg")
    out = wait_for(capsys, "STATE config fetched")
    assert "FCW1  STATE config fetched" in out and "127.0.0.1  STATE" not in out


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"serial": "x"}', b'{"stage": 5}', b"\xff\xfe", b""])
def test_event_malformed(served, capsys, body):
    r, _ = req(served, "POST", "/event", body)
    assert r.status == 400
    wait_for(capsys, "400")


def test_post_other_path_404(served):
    r, _ = req(served, "POST", "/ztp.py", b"{}")
    assert r.status == 404


def test_plan_default_and_bad_serial(served):
    r, body = req(served, "GET", "/plan?serial=ABC123")
    plan = json.loads(body)
    assert r.status == 200 and plan["version"] == "17.09.04a"
    assert plan["image"]["name"] == IMAGE_NAME and plan["config"]["md5"] == served.app.default.config.md5
    for q in ("", "?serial=", "?serial=a%20b", "?serial=" + "A" * 33):
        assert req(served, "GET", "/plan" + q)[0].status == 400


def test_plan_per_device_and_exclusive(served, tmp_path, capsys):
    other = tmp_path / "cat9k_iosxe.17.12.01.SPA.bin"
    other.write_bytes(b"o" * 10)
    served.app.devices = {"FOC1": Plan(ServedFile.from_path(other), None, "17.12.01")}
    served.app.__post_init__()  # rebuild routes
    plan = json.loads(req(served, "GET", "/plan?serial=foc1")[1])  # case-insensitive
    assert plan["image"]["name"] == other.name and plan["config"] is None
    assert req(served, "GET", f"/image/{other.name}")[1] == other.read_bytes()
    assert json.loads(req(served, "GET", "/plan?serial=FOC2")[1])["image"]["name"] == IMAGE_NAME
    served.app.exclusive = True
    assert req(served, "GET", "/plan?serial=FOC2")[0].status == 404
    wait_for(capsys, "serial not in device list")


def test_same_name_different_files_rejected(tmp_path):
    a, b = tmp_path / "a" / "x.bin", tmp_path / "b" / "x.bin"
    for f in (a, b):
        f.parent.mkdir()
        f.write_bytes(f.parent.name.encode())
    with pytest.raises(ValueError):
        App(Plan(ServedFile.from_path(a), None, "1"), devices={"S": Plan(ServedFile.from_path(b), None, "1")})


def test_device_script_fetch_plan_roundtrip(served):
    """The real on-device fetch_plan() against the real server."""
    _, body = req(served, "GET", "/ztp.py", headers={"Host": f"127.0.0.1:{served.port}"})
    ns = {"_ZTP_NO_AUTORUN": True}
    sys.modules["cli"] = types.SimpleNamespace(cli=None, configure=None)
    try:
        exec(compile(body, "ztp.py", "exec"), ns)
    finally:
        del sys.modules["cli"]
    ns["SERIAL"] = "FOC9"
    assert ns["fetch_plan"]()["image"]["name"] == IMAGE_NAME
    served.app.exclusive = True
    with pytest.raises(ns["Abort"], match="no plan for serial FOC9"):
        ns["fetch_plan"]()
