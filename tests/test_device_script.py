"""Run the rendered device script against a fake on-box `cli` module."""
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from ztp.files import Plan, ServedFile
from ztp.server import App, render_script

SHOW_VERSION = """Cisco IOS XE Software, Version {ver}
Cisco IOS Software [Cupertino], Catalyst L3 Switch Software (CAT9K_IOSXE), Version 17.9.4a, RELEASE
Model Number                       : C9300-24P
System Serial Number               : FCW1234ABCD
"""
IMG = "cat9k_iosxe.17.09.04a.SPA.bin"


class Device:
    def __init__(self, version="17.06.01", free=10**10, md5_ok=True, copy_ok=True, on_flash=()):
        self.version, self.free = version, free
        self.md5_ok, self.copy_ok = md5_ok, copy_ok
        self.flash = set(on_flash)
        self.cmds, self.configs = [], []

    def cli(self, cmd):
        self.cmds.append(cmd)
        if cmd.startswith("show version"):
            return SHOW_VERSION.format(ver=self.version)
        if cmd.startswith("dir flash:"):
            return f"11353194496 bytes total ({self.free} bytes free)"
        if cmd.startswith("copy http"):
            if not self.copy_ok:
                return "%Error opening http://x (Connection timed out)"
            self.flash.add(cmd.split("flash:")[-1])
            return "[OK - 1234 bytes]"
        if cmd.startswith("verify /md5"):
            name = cmd.split()[2][len("flash:"):]
            if name not in self.flash:
                return f"%Error opening flash:{name} (No such file or directory)"
            return "Verified (flash:x) = abc" if self.md5_ok else "%Error verifying flash:x\nComputed = a\nExpected = b"
        if cmd.startswith("event manager run"):
            return ""
        return "[OK]"

    def configure(self, c):
        self.configs.append(c)

    def count(self, prefix):
        return sum(c.startswith(prefix) for c in self.cmds)


@pytest.fixture
def app(tmp_path):
    img, cfg = tmp_path / IMG, tmp_path / "day0.cfg"
    img.write_bytes(b"i" * 5000)
    cfg.write_text("hostname x\n")
    return App(Plan(ServedFile.from_path(img), ServedFile.from_path(cfg), "17.09.04a"))


def load(app, dev, monkeypatch, capture_events=True, plan=None, fake_plan=True):
    mod = types.ModuleType("cli")
    mod.cli, mod.configure, mod.configurep = dev.cli, dev.configure, dev.configure
    monkeypatch.setitem(sys.modules, "cli", mod)
    ns = {"_ZTP_NO_AUTORUN": True, "__name__": "ztp_script"}
    exec(compile(render_script(app, "127.0.0.1:1"), "ztp.py", "exec"), ns)
    ns["UPGRADE_WAIT"] = 0
    if fake_plan:
        ns["fetch_plan"] = lambda: (plan or app.default).as_json()
    dev.events, dev.extras = [], []
    if capture_events:
        ns["report"] = lambda stage, msg="", **kw: (dev.events.append(stage), dev.extras.append(kw))
    return ns


CONFIG_EVENTS = ["config_downloading", "config_applying", "config_applied", "complete"]


def test_renders_and_compiles(app):
    compile(render_script(app, "10.0.0.1:8080"), "ztp.py", "exec")


def test_version_matches_commits_cleans_and_replaces_config(app, monkeypatch):
    dev = Device(version="17.09.04a")  # IOS banner may show 17.9.4a; normalised
    assert load(app, dev, monkeypatch)["main"]() == 0
    assert dev.count("event manager run ztp-upgrade") == 0 and dev.count("copy http://127.0.0.1:1/image") == 0
    assert dev.cmds.index("install commit") < dev.cmds.index("event manager run ztp-cleanup")
    assert dev.count("configure replace flash:day0.cfg force") == 1 and dev.count("write memory") == 1
    assert dev.extras[0] == {"model": "C9300-24P", "version": "17.09.04a"}
    assert dev.events == ["started", "image_skip"] + CONFIG_EVENTS


def test_no_config_assigned_skips_config(app, monkeypatch):
    dev = Device(version="17.09.04a")
    plan = Plan(app.default.image, None, "17.09.04a")
    assert load(app, dev, monkeypatch, plan=plan)["main"]() == 0
    assert dev.count("configure replace") == 0 and dev.count("write memory") == 0
    assert dev.events == ["started", "image_skip", "config_skip", "complete"]
    assert dev.configs[-1] == "no file prompt quiet"


def test_skip_image_with_unpadded_version(app, monkeypatch):
    dev = Device(version="17.9.4a")
    assert load(app, dev, monkeypatch)["main"]() == 0
    assert dev.count("event manager run ztp-upgrade") == 0


def test_upgrade_runs_applet_once_then_times_out(app, monkeypatch):
    dev = Device(version="17.06.01")
    assert load(app, dev, monkeypatch)["main"]() == 1  # a real device reloads before the wait ends
    assert dev.cmds.index("event manager run ztp-cleanup") < dev.cmds.index(f"copy http://127.0.0.1:1/image/{IMG} flash:{IMG}")
    assert dev.count("event manager run ztp-upgrade") == 1
    assert dev.count(f"verify /md5 flash:{IMG} " + app.default.image.md5) == 2  # before and after the copy
    upgrade = next(c for c in dev.configs if isinstance(c, list) and c[0] == "event manager applet ztp-upgrade")
    assert f'action 2.0 cli command "install add file flash:{IMG}"' in upgrade
    assert dev.count("configure replace") == 0 and dev.events[-2:] == ["image_installing", "failed"]
    assert 'action 2.1 syslog msg "ZTP: install add: $_cli_result"' in upgrade  # EEM's own variable survives rendering
    diag = dev.cmds.index("show event manager history events")
    assert diag > dev.cmds.index("event manager run ztp-upgrade") and "show install summary" in dev.cmds[diag:]


def test_syslog_pointed_at_server(app, monkeypatch):
    dev = Device(version="17.09.04a")
    assert load(app, dev, monkeypatch)["main"]() == 0
    assert ["logging host 127.0.0.1 transport udp port 1", "logging trap informational"] in dev.configs


def test_image_already_on_flash_is_not_downloaded(app, monkeypatch):
    dev = Device(version="17.06.01", free=100, on_flash=[IMG])  # no space needed either
    assert load(app, dev, monkeypatch)["main"]() == 1
    assert dev.count("copy http") == 0 and dev.count("dir flash:") == 0
    assert dev.count("event manager run ztp-upgrade") == 1


def test_abort_on_md5_mismatch(app, monkeypatch):
    dev = Device(md5_ok=False)
    assert load(app, dev, monkeypatch)["main"]() == 1
    assert dev.count("event manager run ztp-upgrade") == 0 and dev.events[-1] == "failed"


def test_abort_on_insufficient_space(app, monkeypatch):
    dev = Device(free=100)
    assert load(app, dev, monkeypatch)["main"]() == 1
    assert dev.count("copy http") == 0 and dev.count("event manager run ztp-upgrade") == 0


def test_abort_on_copy_failure(app, monkeypatch):
    dev = Device(copy_ok=False)
    assert load(app, dev, monkeypatch)["main"]() == 1 and dev.count("event manager run ztp-upgrade") == 0


def test_event_failures_do_not_break_provisioning(app, monkeypatch):
    dev = Device(version="17.09.04a")
    ns = load(app, dev, monkeypatch, capture_events=False)  # real report(): guest-share not writable
    assert ns["main"]() == 0


def test_build_pyz_runs_isolated(tmp_path):
    root = Path(__file__).resolve().parent.parent
    pyz = tmp_path / "ztp.pyz"
    subprocess.run(["bash", str(root / "scripts/build.sh"), str(pyz)], check=True, capture_output=True)
    out = subprocess.run([sys.executable, "-I", str(pyz), "--version"], check=True, capture_output=True, text=True).stdout
    assert out.startswith("ztp ")
    code = "import sys;sys.path.insert(0,sys.argv[1]);from ztp.server import _template;print(len(_template()))"
    n = subprocess.run([sys.executable, "-I", "-c", code, str(pyz)], check=True, capture_output=True, text=True).stdout
    assert int(n) > 1000


def test_config_only_never_upgrades(app, monkeypatch):
    dev = Device(version="17.06.01")  # differs from anything, but no image is assigned
    plan = Plan(None, app.default.config, None)
    assert load(app, dev, monkeypatch, plan=plan)["main"]() == 0
    assert dev.count("event manager run") == 0 and dev.count("install") == 0 and dev.count("dir flash:") == 0
    assert dev.events == ["started", "image_skip"] + CONFIG_EVENTS


def test_real_transport_via_guest_share(app, monkeypatch, tmp_path):
    """report()/fetch_plan()/send_log() go through guest-share files + IOS copy, never the network."""
    dev = Device(version="17.09.04a")
    sent, logs, inner = [], [], dev.cli

    def cli(cmd):
        if cmd == "copy flash:guest-share/event.json http://127.0.0.1:1/event":
            assert dev.configs[0] == "file prompt quiet"  # before any copy can prompt
            sent.append(json.loads((tmp_path / "event.json").read_text()))
            return "[OK - 80 bytes]"
        if cmd == "copy flash:guest-share/ztp.log http://127.0.0.1:1/log/FCW1234ABCD":
            logs.append((tmp_path / "ztp.log").read_text())
            return "[OK - 900 bytes]"
        if cmd == "copy http://127.0.0.1:1/plan/FCW1234ABCD flash:guest-share/plan.json":
            (tmp_path / "plan.json").write_text(json.dumps(app.default.as_json()))
            return "[OK - 300 bytes]"
        return inner(cmd)

    dev.cli = cli
    ns = load(app, dev, monkeypatch, capture_events=False, fake_plan=False)
    ns["SHARE"] = str(tmp_path) + "/"
    assert ns["main"]() == 0
    assert [e["stage"] for e in sent] == ["started", "image_skip"] + CONFIG_EVENTS
    assert sent[0]["serial"] == "FCW1234ABCD" and sent[0]["model"] == "C9300-24P"
    # sent in two pieces (before the config replace, then at the end), no line twice
    assert len(logs) == 2 and "configure replace" not in logs[0] and "configure replace" in logs[1]
    assert "Model Number" in logs[0] and "Model Number" not in logs[1]


def test_plan_copy_failure_aborts(app, monkeypatch, tmp_path):
    dev = Device(version="17.09.04a")
    inner = dev.cli
    dev.cli = lambda c: "%Error opening http://x (No such file or directory)" if "/plan/" in c else inner(c)
    ns = load(app, dev, monkeypatch, fake_plan=False)
    ns["SHARE"] = str(tmp_path) + "/"
    (tmp_path / "plan.json").write_text("{}")  # stale file must not be used
    assert ns["main"]() == 1 and dev.events[-1] == "failed"
