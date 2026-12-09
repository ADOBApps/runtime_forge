"""Build a tiny synthetic wheel for the tests."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import zipfile
from pathlib import Path

DEMO_INIT = 'VALUE = 42\n\n\ndef add(a, b):\n    return a + b\n'


def _digest(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def build_demo_wheel(directory: Path, version: str = "1.0") -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    dist = "demo_pkg"
    name = f"{dist}-{version}-py3-none-any.whl"
    path = directory / name
    files = {
        f"{dist}/__init__.py": DEMO_INIT.encode(),
        f"{dist}-{version}.dist-info/METADATA":
            f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n".encode(),
        f"{dist}-{version}.dist-info/WHEEL":
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = io.StringIO()
    writer = csv.writer(record, lineterminator="\n")
    for relative, data in files.items():
        writer.writerow([relative, f"sha256={_digest(data)}", str(len(data))])
    writer.writerow([f"{dist}-{version}.dist-info/RECORD", "", ""])
    files[f"{dist}-{version}.dist-info/RECORD"] = record.getvalue().encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for relative, data in files.items():
            archive.writestr(relative, data)
    return path


def build_raw_wheel(path: Path, entries: dict[str, bytes]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path
