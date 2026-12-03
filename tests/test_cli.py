import socket

import pytest

from ztp import __version__, cli
from ztp.files import parse_version
from ztp.server import ZtpServer


@pytest.fixture
def files(tmp_path):
    img = tmp_path / "cat9k_iosxe.17.09.04a.SPA.bin"
    img.write_bytes(b"x" * 1000)
    cfg = tmp_path / "day0.cfg"
    cfg.write_text("hostname a\n")
    return img, cfg


def run(*args):
    return cli.main([str(a) for a in args])


def test_version(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert __version__ in capsys.readouterr().out


@pytest.mark.parametrize("name,expected", [
    ("cat9k_iosxe.17.09.04a.SPA.bin", "17.09.04a"),
    ("cat9k_lite_iosxe.17.12.03.SPA.bin", "17.12.03"),
    ("random.bin", None),
])
def test_parse_version(name, expected):
    assert parse_version(name) == expected


def test_missing_files(files, tmp_path, capsys):
    img, cfg = files
    assert run("--image", tmp_path / "nope.bin", "--config", cfg) == 1
    assert run("--image", img, "--config", tmp_path) == 1
    assert "not a file" in capsys.readouterr().err


def test_unreadable_file(files, capsys):
    import os
    img, cfg = files
    if os.geteuid() == 0:
        pytest.skip("root can read anything")
    cfg.chmod(0)
    assert run("--image", img, "--config", cfg, "--port", 0) == 1
    assert "not readable" in capsys.readouterr().err


def test_unparseable_version_needs_override(files, tmp_path, monkeypatch, capsys):
    _, cfg = files
    odd = tmp_path / "firmware.bin"
    odd.write_bytes(b"x")
    assert run("--image", odd, "--config", cfg, "--port", 0) == 1
    assert "--version-override" in capsys.readouterr().err
    monkeypatch.setattr(ZtpServer, "serve_forever", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    assert run("--image", odd, "--config", cfg, "--port", 0, "--version-override", "1.2.3") == 0
    assert "target version: 1.2.3" in capsys.readouterr().out


def test_unsafe_filename(files, tmp_path, capsys):
    _, cfg = files
    bad = tmp_path / "my image.bin"
    bad.write_bytes(b"x")
    assert run("--image", bad, "--config", cfg, "--version-override", "1") == 1


def test_port_in_use(files, capsys):
    img, cfg = files
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    assert run("--image", img, "--config", cfg, "--bind", "127.0.0.1", "--port", s.getsockname()[1]) == 1
    assert "cannot bind" in capsys.readouterr().err
    s.close()


def test_banner_and_clean_shutdown(files, monkeypatch, capsys):
    img, cfg = files
    monkeypatch.setattr(ZtpServer, "serve_forever", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    assert run("--image", img, "--config", cfg, "--port", 0) == 0
    out = capsys.readouterr().out
    assert "hashing" in out and "md5" in out and "sha256" in out and "/ztp.py" in out and "all interfaces" in out


def test_devices_csv(files, tmp_path, monkeypatch, capsys):
    img, cfg = files
    img2 = tmp_path / "cat9k_iosxe.17.12.01.SPA.bin"
    img2.write_bytes(b"y")
    csv = tmp_path / "devices.csv"
    csv.write_text(f"# comment\nfoc1,{img},,{cfg}\n\nFOC2,{img2.name}\n")  # 2nd path is relative to the CSV
    seen = []
    monkeypatch.setattr(ZtpServer, "serve_forever", lambda self: (seen.append(self.app), (_ for _ in ()).throw(KeyboardInterrupt))[1])
    assert run("--devices", csv, "--exclusive", "--port", 0) == 0  # no --image/--config needed
    app = seen[0]
    assert set(app.devices) == {"FOC1", "FOC2"} and app.exclusive and app.default is None
    assert app.devices["FOC2"].config is None and app.devices["FOC2"].version == "17.12.01"
    assert "device FOC2" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["FOC1\n", "FOC1,a.bin,b,c\n", "bad serial,x.bin\n", "FOC1,x.bin\nfoc1,x.bin\n", "FOC1,missing.bin\n", ""])
def test_devices_csv_errors(files, tmp_path, text):
    csv = tmp_path / "d.csv"
    csv.write_text(text)
    assert run("--devices", csv, "--port", 0) == 1


def test_exclusive_needs_devices(files):
    img, cfg = files
    with pytest.raises(SystemExit):
        cli.main(["--image", str(img), "--config", str(cfg), "--exclusive"])


def test_image_only_or_config_only(files, monkeypatch):
    img, cfg = files
    seen = []
    monkeypatch.setattr(ZtpServer, "serve_forever", lambda self: (seen.append(self.app), (_ for _ in ()).throw(KeyboardInterrupt))[1])
    assert run("--image", img, "--port", 0) == 0
    assert seen[0].default.config is None and seen[0].default.image is not None
    assert run("--config", cfg, "--port", 0) == 0  # no image, so no version needed
    assert seen[1].default.image is None and seen[1].default.version is None
    with pytest.raises(SystemExit):
        cli.main(["--port", "0"])


def test_md5_flag(files, monkeypatch, capsys):
    import hashlib
    img, cfg = files
    good = hashlib.md5(img.read_bytes()).hexdigest()
    monkeypatch.setattr(ZtpServer, "serve_forever", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    assert run("--image", img, "--md5", good.upper(), "--port", 0) == 0
    assert "checksums match" in capsys.readouterr().out
    assert run("--image", img, "--md5", "0" * 32, "--port", 0) == 1
    assert "corrupt" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["--image", str(img), "--md5", "xyz"])
    with pytest.raises(SystemExit):
        cli.main(["--config", str(cfg), "--md5", good])  # nothing to check it against


def test_devices_csv_md5_column(files, tmp_path, monkeypatch):
    import hashlib
    img, cfg = files
    good = hashlib.md5(img.read_bytes()).hexdigest()
    monkeypatch.setattr(ZtpServer, "serve_forever", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    csv = tmp_path / "d.csv"
    csv.write_text(f"FOC1,{img},{good},{cfg}\nFOC2,{img},{good}\n")
    assert run("--devices", csv, "--port", 0) == 0
    csv.write_text(f"FOC1,{img},{'0' * 32}\n")
    assert run("--devices", csv, "--port", 0) == 1
    csv.write_text(f"FOC1,{img},{cfg}\n")  # old column order: config where md5 now goes
    assert run("--devices", csv, "--port", 0) == 1
