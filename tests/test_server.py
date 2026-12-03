import http.client
import json
import socket
import struct
import threading
import time

import pytest
from conftest import IMAGE_NAME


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
    assert served.app.image.md5 in text and served.app.config.md5 in text
    assert f"/image/{IMAGE_NAME}" in text and "17.09.04a" in text


def test_script_host_header_and_bad_host(served):
    _, body = req(served, "GET", "/ztp.py", headers={"Host": "10.1.2.3:9000"})
    assert b"http://10.1.2.3:9000/image/" in body
    r, _ = req(served, "GET", "/ztp.py", headers={"Host": 'x"; import os #'})
    assert r.status == 400


def test_advertise_overrides_host(served):
    served.app.advertise = "192.0.2.9:80"
    _, body = req(served, "GET", "/ztp.py", headers={"Host": "10.1.2.3:9000"})
    assert b"http://192.0.2.9:80/image/" in body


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
