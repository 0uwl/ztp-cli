"""Served-file model: path, size, hashes, and version parsing."""
from __future__ import annotations

import csv
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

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


@dataclass(frozen=True)
class Plan:
    """What one device gets. A missing image or config means that step is skipped."""
    image: Optional[ServedFile]
    config: Optional[ServedFile]
    version: Optional[str]  # target version of `image`

    def as_json(self) -> dict:
        def f(sf: Optional[ServedFile], **extra: object) -> Optional[dict]:
            return None if sf is None else {"name": sf.name, "size": sf.size, "md5": sf.md5, **extra}
        return {"version": self.version, "image": f(self.image), "config": f(self.config)}


MD5_RE = re.compile(r"[0-9a-fA-F]{32}")


def read_devices(path: Path) -> Dict[str, Tuple[Path, Optional[str], Optional[Path]]]:
    """Parse `serial,image[,md5[,config]]` rows (md5 and config may be empty).
    Blank lines and #comments are ignored; relative paths are relative to the CSV."""
    rows: Dict[str, Tuple[Path, Optional[str], Optional[Path]]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for n, row in enumerate(csv.reader(f), 1):
            row = [c.strip() for c in row]
            if not any(row) or row[0].startswith("#"):
                continue
            if not 2 <= len(row) <= 4 or not row[1]:
                raise ValueError(f"{path}:{n}: expected serial,image[,md5[,config]]")
            serial = row[0].upper()
            if not re.fullmatch(r"[A-Z0-9]{1,32}", serial):
                raise ValueError(f"{path}:{n}: bad serial {row[0]!r}")
            if serial in rows:
                raise ValueError(f"{path}:{n}: duplicate serial {serial}")
            md5 = row[2].lower() if len(row) > 2 and row[2] else None
            if md5 and not MD5_RE.fullmatch(md5):
                raise ValueError(f"{path}:{n}: md5 must be 32 hex digits (columns are serial,image,md5,config)")
            rows[serial] = (path.parent / row[1], md5, path.parent / row[3] if len(row) > 3 and row[3] else None)
    return rows
