import threading
from types import SimpleNamespace

import pytest

from ztp.files import Plan, ServedFile
from ztp.server import App, ZtpServer

IMAGE_NAME = "cat9k_iosxe.17.09.04a.SPA.bin"
IMAGE_SIZE = 32 * 1024 * 1024  # big enough that an aborted client can't fit it all in socket buffers


@pytest.fixture
def served(tmp_path):
    image = tmp_path / IMAGE_NAME
    image.write_bytes((b"0123456789abcdef" * 65536) * (IMAGE_SIZE // (16 * 65536)))
    config = tmp_path / "day0.cfg"
    config.write_text("hostname ztp-test\n")
    app = App(Plan(ServedFile.from_path(image), ServedFile.from_path(config), "17.09.04a"))
    server = ZtpServer(("127.0.0.1", 0), app)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield SimpleNamespace(app=app, port=server.server_address[1], image=image, config=config)
    server.shutdown()
    server.server_close()
