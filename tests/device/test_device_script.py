"""Run the served device script against a fake on-box `cli` module."""
import sys
import types

import pytest
from conftest import IMAGE_NAME, get

SHOW_VERSION = """Cisco IOS XE Software, Version {ver}
Cisco IOS Software [Cupertino], Catalyst L3 Switch Software (CAT9K_IOSXE), Version 17.9.4a, RELEASE
Model Number                       : C9300-24P
System Serial Number               : FCW1234ABCD
"""


class Device:
    def __init__(self, version="17.06.01", free=10**10, md5_ok=True, copy_ok=True, install_ok=True):
        self.version, self.free = version, free
        self.md5_ok, self.copy_ok, self.install_ok = md5_ok, copy_ok, install_ok
        self.cmds, self.configs = [], []

    def cli(self, cmd):
        self.cmds.append(cmd)
        if cmd.startswith("show version"):
            return SHOW_VERSION.format(ver=self.version)
        if cmd.startswith("dir flash:"):
            return f"11353194496 bytes total ({self.free} bytes free)"
        if cmd.startswith("copy http"):
            return "[OK - 1234 bytes]" if self.copy_ok else "%Error opening http://x (Connection timed out)"
        if cmd.startswith("verify /md5"):
            return "Verified (flash:x) = abc" if self.md5_ok else "%Error verifying flash:x\nComputed = a\nExpected = b"
        if cmd.startswith("install add"):
            return "SUCCESS: install_add_activate_commit" if self.install_ok else "FAILED: install_add_activate_commit"
        return "[OK]"

    def configure(self, c):
        self.configs.append(c)

    def count(self, prefix):
        return sum(c.startswith(prefix) for c in self.cmds)


def exec_script(source, dev, monkeypatch):
    mod = types.ModuleType("cli")
    mod.cli, mod.configure, mod.configurep = dev.cli, dev.configure, dev.configure
    monkeypatch.setitem(sys.modules, "cli", mod)
    ns = {"_ZTP_NO_AUTORUN": True, "__name__": "ztp_script"}
    exec(compile(source, "ztp.py", "exec"), ns)
    return ns


@pytest.fixture
def load(script, default_plan, monkeypatch):
    def _load(dev, capture_events=True, plan=None):
        ns = exec_script(script, dev, monkeypatch)
        ns["fetch_plan"] = lambda: plan or default_plan
        dev.events, dev.extras = [], []
        if capture_events:
            ns["report"] = lambda stage, msg="", **kw: (dev.events.append(stage), dev.extras.append(kw))
        return ns
    return _load


def test_served_script_compiles_and_has_address(server):
    text = get(server, "/ztp.py", host="10.0.0.1:8080")
    compile(text, "ztp.py", "exec")
    assert 'SERVER = "http://10.0.0.1:8080"\n' in text


def test_skip_image_when_version_matches(load):
    dev = Device(version="17.09.04a")  # IOS banner may show 17.9.4a; normalised
    assert load(dev)["main"]() == 0
    assert dev.count("install") == 0 and dev.count("copy http://127.0.0.1:1/image") == 0
    assert dev.count("copy http://127.0.0.1:1/config/day0.cfg flash:day0.cfg") == 1
    assert dev.count("copy flash:day0.cfg running-config") == 1 and dev.count("write memory") == 1
    assert dev.extras[0] == {"model": "C9300-24P", "version": "17.09.04a"}
    assert dev.events == ["started", "image_skip", "config_downloading", "config_applied", "complete"]


def test_no_config_assigned_skips_config(load, default_plan):
    dev = Device(version="17.09.04a")
    assert load(dev, plan=dict(default_plan, config=None))["main"]() == 0
    assert dev.count("copy flash:") == 0 and dev.count("write memory") == 0
    assert dev.events == ["started", "image_skip", "config_skip", "complete"]
    assert dev.configs[-1] == "no file prompt quiet"


def test_skip_image_with_unpadded_version(load):
    dev = Device(version="17.9.4a")
    assert load(dev)["main"]() == 0
    assert dev.count("install") == 0


def test_install_exactly_once_when_version_differs(load, server):
    dev = Device(version="17.06.01")
    assert load(dev)["main"]() == 0
    assert dev.count(f"copy http://127.0.0.1:1/image/{IMAGE_NAME} flash:{IMAGE_NAME}") == 1
    assert dev.count(f"install add file flash:{IMAGE_NAME} activate commit") == 1
    assert dev.count(f"verify /md5 flash:{IMAGE_NAME} {server.image_md5}") == 1
    assert dev.count("write memory") == 0 and "config_applied" not in dev.events  # reload ends this run


def test_abort_on_md5_mismatch(load):
    dev = Device(md5_ok=False)
    assert load(dev)["main"]() == 1
    assert dev.count("install") == 0 and dev.events[-1] == "failed"


def test_abort_on_insufficient_space(load):
    dev = Device(free=100)
    assert load(dev)["main"]() == 1
    assert dev.count("copy http") == 0 and dev.count("install") == 0


def test_abort_on_copy_failure_and_install_failure(load):
    dev = Device(copy_ok=False)
    assert load(dev)["main"]() == 1 and dev.count("install") == 0
    dev = Device(install_ok=False)
    assert load(dev)["main"]() == 1 and dev.count("install") == 1


def test_event_failures_do_not_break_provisioning(load):
    dev = Device(version="17.09.04a")
    ns = load(dev, capture_events=False)  # real report(): server unreachable
    assert ns["main"]() == 0


def test_config_only_never_upgrades(load, default_plan):
    dev = Device(version="17.06.01")  # differs from anything, but no image is assigned
    assert load(dev, plan=dict(default_plan, image=None, version=None))["main"]() == 0
    assert dev.count("install") == 0 and dev.count("dir flash:") == 0
    assert dev.events == ["started", "image_skip", "config_downloading", "config_applied", "complete"]


def test_fetch_plan_and_report_against_real_server(server, monkeypatch):
    """The real on-device fetch_plan() and report() against the Go server."""
    ns = exec_script(get(server, "/ztp.py", host=f"127.0.0.1:{server.port}"), Device(), monkeypatch)
    ns["SERIAL"] = "FOC9"
    plan = ns["fetch_plan"]()
    assert plan["image"]["name"] == IMAGE_NAME and plan["version"] == "17.09.04a"
    assert plan["config"]["name"] == "day0.cfg" and plan["image"]["md5"] == server.image_md5
    ns["report"]("started", "hello", model="C9300", version="17.6.1")  # must not raise
    ns["SERIAL"] = "bad serial"
    with pytest.raises(ns["Abort"], match="no plan for serial bad serial: HTTP 400"):
        ns["fetch_plan"]()
