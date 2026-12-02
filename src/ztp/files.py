"""Served-file model: path, size, hashes, and version parsing."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CHUNK = 1 << 20

# cat9k_iosxe.17.09.04a.SPA.bin, cat9k_lite_iosxe.17.09.04a.SPA.bin -> 17.09.04a
_VERSION_RE = re.compile(r"iosxe\.(\d+(?:\.\d+)+[A-Za-z]?)\.SPA")
# Names end up in IOS commands and URLs: keep them boring.
_SAFE_NAME_RE = re.compile(r"[\w.+-]+")


def parse_version(filename: str) -> Optional[str]:
    m = _VERSION_RE.search(filename)
    return m.group(1) if m else None


def is_safe_name(name: str) -> bool:
    return _SAFE_NAME_RE.fullmatch(name) is not None


@dataclass(frozen=True)
class ServedFile:
    path: Path
    size: int
    md5: str
    sha256: str

    @property
    def name(self) -> str:
        return self.path.name

    @classmethod
    def from_path(cls, path: Path) -> "ServedFile":
        """Hash once, in a single pass."""
        md5, sha = hashlib.md5(), hashlib.sha256()
        size = 0
        with open(path, "rb") as f:
            while chunk := f.read(CHUNK):
                md5.update(chunk)
                sha.update(chunk)
                size += len(chunk)
        return cls(Path(path), size, md5.hexdigest(), sha.hexdigest())
