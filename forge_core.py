"""Runtime Forge core: hash-locked, per-plugin Python runtimes.

Design rules enforced here:

* wheels are the only input; every file is verified against the lock SHA-256
  before it is extracted;
* extraction is bounded (per file and total) and refuses absolute paths,
  ``..``, drive letters and Windows device names;
* an install is staged, then renamed into place, and recorded in a history so
  rollback is a stack, not a toggle;
* the host is a persistent process (one interpreter per runtime, reused),
  with a per-request timeout and a crash restart;
* nothing here is a security sandbox: the host runs with the user's rights.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import hashlib
import io
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
HOST_NAME = "runtime_host.py"
API_VERSION = "1.0"
LOCK_NAMES = ("runtime.lock.json", "runtime_forge.lock.json")

MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_EXTRACT_TOTAL = 2 * 1024 * 1024 * 1024
MAX_EXTRACT_FILE = 512 * 1024 * 1024
MAX_RECORD_FILES = 20000
LOCK_STALE_SECONDS = 30 * 60
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL",
                   *(f"COM{i}" for i in range(1, 10)),
                   *(f"LPT{i}" for i in range(1, 10))}


class ForgeError(RuntimeError):
    """Base error for Runtime Forge."""


class LockError(ForgeError):
    """Another install holds the runtime lock."""


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

def qah_home() -> Path:
    override = os.environ.get("QAH_HOME")
    return Path(override).expanduser() if override else Path.home() / "QAH"


def runtimes_dir() -> Path:
    root = qah_home() / "runtimes"
    root.mkdir(parents=True, exist_ok=True)
    return root


def wheel_cache_dir() -> Path:
    root = qah_home() / "runtime_cache" / "wheels"
    root.mkdir(parents=True, exist_ok=True)
    return root


def runtime_root(plugin_id: str) -> Path:
    if not ID_RE.fullmatch(str(plugin_id)):
        raise ValueError(f"Invalid plugin id: {plugin_id!r}")
    root = runtimes_dir() / plugin_id
    root.mkdir(parents=True, exist_ok=True)
    return root


def plugins_dir() -> Path:
    """Where installed plugins live (the runtime lock sits next to one)."""
    return qah_home() / "plugins" / "python_plugins"


def find_lock(plugin_dir: Path) -> Optional[Path]:
    """The runtime lock a plugin ships, if any."""
    plugin_dir = Path(plugin_dir)
    for name in LOCK_NAMES:
        candidate = plugin_dir / name
        if candidate.is_file():
            return candidate
    return None


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# Interpreter resolution
# ---------------------------------------------------------------------------

def _probe(command: List[str]) -> Optional[Dict[str, Any]]:
    try:
        completed = subprocess.run(
            command + ["-I", "-c", "import sys;print(sys.version.split()[0]);print(sys.executable)"],
            capture_output=True, text=True, timeout=6,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if len(lines) < 2 or not re.match(r"^\d+\.\d+", lines[0]):
        return None
    return {"command": command, "version": lines[0], "executable": lines[-1]}


def find_python() -> Optional[Dict[str, Any]]:
    candidates: List[List[str]] = []
    if sys.executable and Path(sys.executable).exists():
        candidates.append([sys.executable])
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            candidates.append([found])
    if os.name == "nt":
        py = shutil.which("py")
        if py:
            candidates.append([py, "-3"])
    seen = set()
    for command in candidates:
        key = tuple(command)
        if key in seen:
            continue
        seen.add(key)
        probe = _probe(command)
        if probe:
            return probe
    return None


def python_version_of(command: Sequence[str]) -> str:
    probe = _probe(list(command))
    return probe["version"] if probe else ""


# ---------------------------------------------------------------------------
# Wheel tags
# ---------------------------------------------------------------------------

def parse_wheel_filename(filename: str) -> Dict[str, str]:
    base = Path(filename).name
    if not base.lower().endswith(".whl"):
        raise ValueError(f"Not a wheel: {filename}")
    parts = base[:-4].split("-")
    if len(parts) not in (5, 6):
        raise ValueError(f"Invalid wheel filename: {filename}")
    if len(parts) == 5:
        dist, version, py_tag, abi_tag, platform_tag = parts
        build = ""
    else:
        dist, version, build, py_tag, abi_tag, platform_tag = parts
    return {
        "distribution": dist,
        "version": version,
        "build": build,
        "python_tag": py_tag,
        "abi_tag": abi_tag,
        "platform_tag": platform_tag,
    }


def _platform_tokens() -> Tuple[str, str]:
    """(system, arch) using the *wheel* spelling, not the uname one."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "aarch64"
    elif machine in ("i386", "i686", "x86"):
        arch = "i686"
    else:
        arch = machine
    return system, arch


def _is_musl() -> bool:
    try:
        return "musl" in (platform.libc_ver()[0] or "").lower()
    except Exception:
        return False


def _expand_tag(product: Sequence[str], *groups: Sequence[str]) -> List[str]:
    result = [""]
    for group in groups:
        result = [f"{prefix}-{item}" if prefix else item
                  for prefix in result
                  for item in (str(part) for part in group)]
    return result


def supported_tags(python_version: str) -> Optional[set]:
    """The tag set of a CPython of this version on this machine.

    Uses ``packaging.tags`` when available (it knows manylinux, macOS and
    free-threaded ABI details); returns ``None`` when packaging is absent so
    the caller can fall back to the manual matcher.
    """
    try:
        from packaging.tags import cpython_tags, compatible_tags
    except Exception:
        return None
    match = re.match(r"(\d+)\.(\d+)", str(python_version or ""))
    if not match:
        return None
    major, minor = int(match.group(1)), int(match.group(2))
    abis = [f"cp{major}{minor}"]
    tags = set()
    try:
        for tag in cpython_tags(python_version=(major, minor), abis=abis):
            tags.add(str(tag))
        for tag in compatible_tags(python_version=(major, minor)):
            tags.add(str(tag))
    except Exception:
        return None
    return tags or None


def _manual_compatible(tags: Dict[str, str], python_version: str) -> Tuple[bool, str]:
    match = re.match(r"(\d+)\.(\d+)", str(python_version or ""))
    if not match:
        return False, f"Unknown Python version: {python_version!r}"
    major, minor = match.group(1), match.group(2)
    cp = f"cp{major}{minor}"
    pys = tags["python_tag"].split(".")
    abis = tags["abi_tag"].split(".")
    plats = tags["platform_tag"].split(".")

    cp_versions = [p for p in pys if p.startswith("cp") and p[2:].isdigit()]
    py_ok = (
        cp in pys
        or f"py{major}" in pys
        or "py3" in pys
        or any(int(v[2:]) <= int(f"{major}{minor}") for v in cp_versions)
    )
    if not py_ok:
        return False, f"Python tag {tags['python_tag']} does not match {python_version}"

    abi_ok = False
    for abi in abis:
        if abi == "none":
            abi_ok = True
        elif abi == cp:
            abi_ok = True
        elif abi == "abi3" and cp_versions:
            # stable ABI: the wheel may target an older CPython
            abi_ok = all(int(v[2:]) <= int(f"{major}{minor}") for v in cp_versions)
        elif abi.startswith("cp") and abi == cp + "m":
            abi_ok = True
    if not abi_ok:
        return False, f"ABI tag {tags['abi_tag']} is not compatible with {cp}"

    system, arch = _platform_tokens()
    arch_tag = {"x86_64": "x86_64", "i686": "i686", "aarch64": "aarch64"}.get(arch, arch)
    platform_ok = False
    for part in plats:
        if part == "any":
            platform_ok = True
            break
        if system == "windows":
            expected = {"x86_64": "win_amd64", "aarch64": "win_arm64",
                        "i686": "win32"}.get(arch)
            if expected and part == expected:
                platform_ok = True
        elif system == "linux":
            if not any(token in part for token in ("manylinux", "musllinux", "linux")):
                continue
            if _is_musl() != ("musllinux" in part) and "musllinux" in part:
                continue
            if arch_tag in part:
                platform_ok = True
        elif system == "darwin":
            if "macosx" not in part:
                continue
            if arch_tag == "x86_64" and ("x86_64" in part or "universal2" in part):
                platform_ok = True
            elif arch_tag == "aarch64" and ("arm64" in part or "universal2" in part):
                platform_ok = True
        if platform_ok:
            break
    if not platform_ok:
        return False, (f"Platform tag {tags['platform_tag']} does not match "
                       f"{system}/{arch}")
    return True, ""


def wheel_compatible(filename: str, python_version: str) -> Tuple[bool, str]:
    try:
        tags = parse_wheel_filename(filename)
    except Exception as exc:
        return False, str(exc)
    supported = supported_tags(python_version)
    if supported is not None:
        expanded = _expand_tag(
            [],
            tags["python_tag"].split("."),
            tags["abi_tag"].split("."),
            tags["platform_tag"].split("."),
        )
        if any(tag in supported for tag in expanded):
            return True, ""
        return False, (f"{tags['python_tag']}-{tags['abi_tag']}-"
                       f"{tags['platform_tag']} is not among the tags of "
                       f"CPython {python_version} on this machine")
    return _manual_compatible(tags, python_version)


# ---------------------------------------------------------------------------
# Lock files
# ---------------------------------------------------------------------------

def lock_from_wheels(
    plugin_id: str,
    wheel_paths: Sequence[Path],
    *,
    interpreter: Optional[Sequence[str]] = None,
    runtime: str = "python",
) -> Dict[str, Any]:
    if not ID_RE.fullmatch(plugin_id):
        raise ValueError(f"Invalid plugin id: {plugin_id!r}")
    command = list(interpreter or (find_python() or {}).get("command") or [])
    version = python_version_of(command) if command else platform.python_version()
    wheels = []
    errors = []
    for path in wheel_paths:
        path = Path(path)
        if not path.is_file():
            errors.append(f"Missing wheel: {path}")
            continue
        try:
            tags = parse_wheel_filename(path.name)
            compatible, reason = wheel_compatible(path.name, version) if version else (True, "")
            if not compatible:
                errors.append(f"{path.name}: {reason}")
                continue
            wheels.append({
                "filename": path.name,
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
                **tags,
                "compatible": compatible,
            })
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")
    if errors:
        raise ValueError("; ".join(errors))
    if not wheels:
        raise ValueError("No wheels selected.")
    return {
        "format": "qah-runtime-lock",
        "version": 1,
        "plugin_id": plugin_id,
        "runtime": runtime,
        "python": version,
        "interpreter": command[-1] if command and command[0] == command[-1] else " ".join(command),
        "wheels": wheels,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def load_lock(path: Path) -> Dict[str, Any]:
    value = _read_json(Path(path), {})
    if not isinstance(value, dict) or value.get("format") != "qah-runtime-lock":
        raise ValueError("Not a Runtime Forge lock file.")
    return value


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def download_wheel(
    url: str,
    destination: Path,
    expected_sha256: str = "",
    *,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    allow_file: bool = False,
    progress: Optional[Callable[[int, int], None]] = None,
    cancel: Optional[Callable[[], bool]] = None,
) -> Path:
    """Download one wheel to ``destination`` (HTTPS only unless allowed)."""
    from urllib.parse import urlparse
    from urllib.request import urlopen

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    parsed = urlparse(url)
    if parsed.scheme == "file" and allow_file:
        source = Path(parsed.path)
        if not source.is_file():
            raise ValueError(f"No such wheel: {source}")
        if source.stat().st_size > max_bytes:
            raise ValueError(f"Wheel is over the {max_bytes} byte limit")
        shutil.copyfile(source, destination)
    elif parsed.scheme == "https":
        partial = destination.with_suffix(destination.suffix + ".part")
        written = 0
        try:
            with urlopen(url, timeout=60) as response, open(partial, "wb") as output:
                final_url = getattr(response, "geturl", lambda: url)()
                if urlparse(final_url).scheme != "https":
                    raise ValueError(f"Redirected to a non-HTTPS URL: {final_url}")
                length = int(response.headers.get("content-length") or 0)
                if length and length > max_bytes:
                    raise ValueError(f"Wheel is {length} bytes, over the {max_bytes} limit")
                while True:
                    if cancel is not None and cancel():
                        raise ForgeError("cancelled")
                    chunk = response.read(1 << 16)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise ValueError(f"Download exceeded {max_bytes} bytes")
                    output.write(chunk)
                    if progress is not None:
                        progress(written, length)
            os.replace(partial, destination)
        finally:
            partial.unlink(missing_ok=True)
    elif parsed.scheme == "http":
        raise ValueError("Plain HTTP is refused; use HTTPS")
    else:
        raise ValueError(f"Unsupported wheel URL: {url}")
    if expected_sha256 and sha256_file(destination).lower() != expected_sha256.lower():
        destination.unlink(missing_ok=True)
        raise ValueError(f"SHA256 mismatch for {destination.name}")
    return destination


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

def _validate_member(name: str) -> List[str]:
    name = name.replace("\\", "/")
    if not name or name.endswith("/"):
        return []
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ValueError(f"Absolute path in wheel: {name}")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"Unsafe path in wheel: {name}")
    for part in parts:
        stem = part.split(".")[0].upper()
        if stem in WINDOWS_DEVICES:
            raise ValueError(f"Windows device name in wheel: {name}")
    return parts


def _safe_extract_wheel(
    wheel: Path,
    site_packages: Path,
    bin_dir: Path,
    *,
    interpreter: str = "",
    max_total: int = MAX_EXTRACT_TOTAL,
    max_file: int = MAX_EXTRACT_FILE,
) -> int:
    count = 0
    total = 0
    seen: set = set()
    dist = parse_wheel_filename(wheel.name)["distribution"]
    with zipfile.ZipFile(wheel) as archive:
        for info in archive.infolist():
            raw = info.filename
            parts = _validate_member(raw)
            if not parts:
                continue
            if info.file_size > max_file:
                raise ValueError(f"{raw}: {info.file_size} bytes, over the per-file limit")
            total += info.file_size
            if total > max_total:
                raise ValueError(f"{wheel.name}: total extracted size over the limit")

            name = "/".join(parts)
            target_base = site_packages
            for prefix in (f"{dist}.data/purelib/", f"{dist}.data/platlib/"):
                if name.startswith(prefix):
                    name = name[len(prefix):]
                    break
            else:
                if name.startswith(f"{dist}.data/scripts/"):
                    target_base = bin_dir
                    name = name[len(f"{dist}.data/scripts/"):]
                    parts = _validate_member(name)
                    if not parts:
                        continue
                elif name.startswith(f"{dist}.data/data/"):
                    continue          # shared data has no place in a runtime
                elif name.startswith(f"{dist}.data/"):
                    continue

            target = target_base.joinpath(*parts)
            key = str(target).casefold() if os.name == "nt" else str(target)
            if key in seen:
                raise ValueError(f"Duplicate path in wheel: {raw}")
            seen.add(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            data = archive.read(info)
            if target_base == bin_dir and data.startswith(b"#!python"):
                if not interpreter:
                    interpreter = sys.executable
                newline = data.find(b"\n")
                first = b"#!" + str(interpreter).encode() + b"\n"
                data = first + (data[newline + 1:] if newline >= 0 else b"")
            with open(target, "wb") as output:
                output.write(data)
            if target_base == bin_dir and os.name != "nt":
                target.chmod(0o755)
            count += 1
    return count


# ---------------------------------------------------------------------------
# Install / lifecycle
# ---------------------------------------------------------------------------

def _new_build_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


@contextlib.contextmanager
def _runtime_lock(root: Path):
    """One install at a time per plugin (also across processes)."""
    lock_path = root / ".install.lock"
    for _attempt in range(2):
        try:
            handle = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = 0
            if age > LOCK_STALE_SECONDS:
                lock_path.unlink(missing_ok=True)
                continue
            raise LockError(f"another install is running for {root.name}")
        else:
            try:
                os.write(handle, str(os.getpid()).encode())
                os.close(handle)
                yield
            finally:
                lock_path.unlink(missing_ok=True)
            return
    raise LockError(f"could not lock {root}")


def install_lock(
    plugin_id: str,
    lock: Dict[str, Any],
    *,
    wheel_sources: Optional[Dict[str, Path]] = None,
    cache_dir: Optional[Path] = None,
    progress: Optional[Callable[[str], None]] = None,
    cancel: Optional[Callable[[], bool]] = None,
    allow_file: bool = False,
    max_download_bytes: int = MAX_DOWNLOAD_BYTES,
) -> Dict[str, Any]:
    if lock.get("plugin_id") not in ("", plugin_id):
        raise ValueError("Lock file belongs to a different plugin id.")
    root = runtime_root(plugin_id)
    cache = Path(cache_dir) if cache_dir else wheel_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    sources = {name: Path(path) for name, path in (wheel_sources or {}).items()}
    wheels = lock.get("wheels") or []
    if not wheels:
        raise ValueError("Lock file has no wheels.")
    interpreter = str(lock.get("interpreter") or "") or str(
        (find_python() or {}).get("executable") or "")

    with _runtime_lock(root):
        build = _new_build_id()
        staging = root / "versions" / f".{build}.tmp"
        final = root / "versions" / build
        site_packages = staging / "site-packages"
        bin_dir = staging / "bin"
        site_packages.mkdir(parents=True, exist_ok=True)
        bin_dir.mkdir(parents=True, exist_ok=True)
        installed: List[str] = []
        try:
            for index, wheel in enumerate(wheels, 1):
                if cancel is not None and cancel():
                    raise ForgeError("cancelled")
                filename = str(wheel.get("filename") or "")
                if not filename:
                    raise ValueError("Lock entry has no filename.")
                source = sources.get(filename)
                if source is None:
                    source = cache / filename
                if not source.is_file():
                    url = str(wheel.get("url") or "")
                    if not url:
                        raise ValueError(f"Wheel not found and no URL: {filename}")
                    if progress:
                        progress(f"Downloading {filename}...")
                    source = download_wheel(
                        url, cache / filename, str(wheel.get("sha256") or ""),
                        max_bytes=max_download_bytes, allow_file=allow_file,
                        cancel=cancel,
                    )
                expected = str(wheel.get("sha256") or "")
                if not expected:
                    raise ValueError(f"{filename}: lock entry has no sha256")
                if sha256_file(source).lower() != expected.lower():
                    raise ValueError(f"SHA256 mismatch: {filename}")
                compatible, reason = wheel_compatible(
                    filename, str(lock.get("python") or platform.python_version())
                )
                if not compatible:
                    raise ValueError(f"{filename}: {reason}")
                if progress:
                    progress(f"Installing {index}/{len(wheels)}: {filename}")
                _safe_extract_wheel(source, site_packages, bin_dir,
                                    interpreter=interpreter)
                installed.append(filename)
            sbom_payload = {
                "format": "qah-runtime-sbom",
                "version": 1,
                "plugin_id": plugin_id,
                "build": build,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "python": str(lock.get("python") or ""),
                "interpreter": str(lock.get("interpreter") or ""),
                "platform": {
                    "system": platform.system(),
                    "machine": platform.machine(),
                    "implementation": platform.python_implementation(),
                },
                "wheels": [
                    {
                        "filename": str(item.get("filename") or ""),
                        "sha256": str(item.get("sha256") or ""),
                        "size": int(item.get("size") or 0),
                    }
                    for item in wheels
                ],
            }
            _write_json(staging / "runtime.sbom.json", sbom_payload)
            _write_json(staging / "lock.json", lock)
            _write_json(staging / "build.json", {
                "build": build,
                "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "wheels": installed,
            })
            if final.exists():
                shutil.rmtree(final, ignore_errors=True)
            staging.rename(final)

            previous = current_build(plugin_id) or {}
            history = [build] + [item for item in previous.get("history", [])
                                 if item != build]
            current = {
                "plugin_id": plugin_id,
                "build": build,
                "previous": previous.get("build", ""),
                "history": history[:50],
                "site_packages": str(final / "site-packages"),
                "bin": str(final / "bin"),
                "python": str(lock.get("python") or ""),
                "interpreter": str(lock.get("interpreter") or ""),
                "wheels": installed,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            _write_json(root / "current.json", current)
            _sentinel_watch(plugin_id, final)
            return current
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise


def current_build(plugin_id: str) -> Optional[Dict[str, Any]]:
    root = runtime_root(plugin_id)
    current = _read_json(root / "current.json", {})
    return current if isinstance(current, dict) and current.get("build") else None


def activate_build(plugin_id: str, build: str) -> Dict[str, Any]:
    root = runtime_root(plugin_id)
    build_dir = root / "versions" / build
    lock = _read_json(build_dir / "lock.json", {})
    if not lock:
        raise ValueError(f"Build not found: {build}")
    if not (build_dir / "site-packages").is_dir():
        raise ValueError(f"Build {build} has no site-packages")
    current = current_build(plugin_id) or {}
    interpreter = str(lock.get("interpreter") or "")
    if interpreter and not Path(interpreter).exists():
        parts = interpreter.split()
        if not shutil.which(parts[0]):
            raise ValueError(f"Interpreted recorded in {build} is gone: {interpreter}")
    history = [build] + [item for item in current.get("history", [])
                         if item != build]
    new_current = {
        "plugin_id": plugin_id,
        "build": build,
        "previous": current.get("build", ""),
        "history": history[:50],
        "site_packages": str(build_dir / "site-packages"),
        "bin": str(build_dir / "bin"),
        "python": str(lock.get("python") or ""),
        "interpreter": interpreter,
        "wheels": [item.get("filename") for item in lock.get("wheels") or []],
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _write_json(root / "current.json", new_current)
    return new_current


def rollback(plugin_id: str) -> Dict[str, Any]:
    current = current_build(plugin_id)
    if not current:
        raise ValueError("No active runtime.")
    history = [item for item in current.get("history", []) if item != current["build"]]
    if not history:
        raise ValueError("No previous runtime to roll back to.")
    return activate_build(plugin_id, history[0])


def list_builds(plugin_id: str) -> List[str]:
    root = runtime_root(plugin_id)
    versions = root / "versions"
    if not versions.is_dir():
        return []
    return sorted(
        [path.name for path in versions.iterdir()
         if path.is_dir() and not path.name.startswith(".")],
        reverse=True,
    )


def list_runtimes() -> List[Dict[str, Any]]:
    result = []
    root = runtimes_dir()
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not ID_RE.fullmatch(child.name):
            continue
        current = current_build(child.name)
        result.append({
            "plugin_id": child.name,
            "path": str(child),
            "current": current or {},
            "builds": list_builds(child.name),
        })
    return result


def remove_runtime(plugin_id: str) -> None:
    shutdown_host(plugin_id)
    root = runtime_root(plugin_id)
    shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def _record_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return base64.urlsafe_b64encode(hasher.digest()).rstrip(b"=").decode()


def verify_records(site_packages: Path,
                   max_files: int = MAX_RECORD_FILES) -> Dict[str, Any]:
    """Verify every file listed in the ``*.dist-info/RECORD`` hashes."""
    site_packages = Path(site_packages)
    checked = 0
    problems: List[str] = []
    for record in site_packages.rglob("*.dist-info/RECORD"):
        try:
            with open(record, newline="", encoding="utf-8") as handle:
                rows = csv.reader(handle)
                for row in rows:
                    if len(row) < 2 or not row[1]:
                        continue
                    relative, digest = row[0], row[1]
                    target = (site_packages / relative)
                    if not target.is_file():
                        problems.append(f"missing: {relative}")
                        continue
                    algorithm, _, value = digest.partition("=")
                    if algorithm != "sha256" or not value:
                        continue
                    if checked >= max_files:
                        return {"checked": checked, "problems": problems,
                                "truncated": True}
                    checked += 1
                    if _record_digest(target) != value:
                        problems.append(f"modified: {relative}")
                    if len(problems) >= 50:
                        return {"checked": checked, "problems": problems,
                                "truncated": True}
        except Exception as exc:
            problems.append(f"unreadable RECORD {record.name}: {exc}")
    return {"checked": checked, "problems": problems, "truncated": False}


def doctor(plugin_id: str) -> Dict[str, Any]:
    current = current_build(plugin_id)
    if not current:
        return {"ok": False, "detail": "No active runtime."}
    site_packages = Path(current.get("site_packages", ""))
    problems: List[str] = []
    if not site_packages.is_dir():
        problems.append("site-packages is missing")
    lock = _read_json(Path(site_packages).parent / "lock.json", {})
    wheels = lock.get("wheels") or []
    if not wheels:
        problems.append("lock has no wheels")
    interpreter = current.get("interpreter") or ""
    probe = None
    if interpreter:
        command = [interpreter] if Path(interpreter).exists() else interpreter.split()
        probe = _probe(command)
    if not probe:
        probe = find_python()
        if not probe:
            problems.append("no Python interpreter found")
    records = {"checked": 0, "problems": [], "truncated": False}
    if site_packages.is_dir():
        records = verify_records(site_packages)
        problems.extend(f"RECORD {item}" for item in records["problems"][:10])
    return {
        "ok": not problems,
        "plugin_id": plugin_id,
        "current": current,
        "wheels": len(wheels),
        "interpreter": (probe or {}).get("version", ""),
        "records": records,
        "problems": problems,
    }


def _sentinel_watch(plugin_id: str, build_dir: Path) -> None:
    try:
        from plugin_sentinel import sentinel_api  # type: ignore

        sentinel_api.watch_path(build_dir, "runtime",
                                f"{plugin_id} runtime {build_dir.name}")
        for suffix in ("*.dll", "*.so", "*.dylib", "*.pyd"):
            for library in (build_dir / "site-packages").rglob(suffix):
                try:
                    sentinel_api.watch_library(library)
                except Exception:
                    pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Wheel cache
# ---------------------------------------------------------------------------

def wheel_cache_size_mb() -> float:
    cache = wheel_cache_dir()
    if not cache.is_dir():
        return 0.0
    total = sum(path.stat().st_size for path in cache.glob("*.whl") if path.is_file())
    return total / (1024 * 1024)


def prune_wheel_cache(max_mb: float = 2048) -> int:
    cache = wheel_cache_dir()
    if not cache.is_dir():
        return 0
    files = sorted((p for p in cache.glob("*.whl") if p.is_file()),
                   key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    removed = 0
    for path in files:
        if total <= max_mb * 1024 * 1024:
            break
        size = path.stat().st_size
        try:
            path.unlink()
            removed += 1
            total -= size
        except OSError:
            continue
    return removed


# ---------------------------------------------------------------------------
# Runtime host (persistent)
# ---------------------------------------------------------------------------

def host_path() -> Path:
    return Path(__file__).with_name(HOST_NAME)


def _interpreter_command(current: Dict[str, Any]) -> List[str]:
    text = str(current.get("interpreter") or "").strip()
    if text:
        if Path(text).exists():
            return [text]
        if " " in text:
            return text.split()
    found = find_python()
    if not found:
        raise RuntimeError("No Python interpreter available for the runtime host.")
    return list(found["command"])


class RuntimeHost:
    """One interpreter per runtime, reused across requests."""

    def __init__(self, plugin_id: str):
        self.plugin_id = plugin_id
        self._process: Optional[subprocess.Popen] = None
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr: List[str] = []
        self._lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        current = current_build(self.plugin_id)
        if not current:
            raise ValueError("No active runtime.")
        site_packages = str(current.get("site_packages") or "")
        if not Path(site_packages).is_dir():
            raise ValueError("site-packages is missing for this runtime")
        command = _interpreter_command(current) + [
            "-I", "-u", str(host_path()), "--site-packages", site_packages,
        ]
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(Path(site_packages).parent.parent),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        self._queue = queue.Queue()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        for line in process.stdout:
            self._queue.put(line)
        self._queue.put(None)

    def _read_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        for line in process.stderr:
            self._stderr.append(line.rstrip())
            if len(self._stderr) > 200:
                del self._stderr[:100]

    def close(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
        except Exception:
            pass
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    # -- requests --------------------------------------------------------
    def request(self, request: Dict[str, Any], timeout: float = 30) -> Dict[str, Any]:
        with self._lock:
            if self._process is None or self._process.poll() is not None:
                self.start()
            process = self._process
            assert process is not None and process.stdin is not None
            try:
                process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
                process.stdin.flush()
            except Exception as exc:
                self.close()
                return {"ok": False, "error": f"host write failed: {exc}"}
            try:
                line = self._queue.get(timeout=timeout)
            except queue.Empty:
                self.close()
                return {"ok": False, "error": f"Runtime host timed out after {timeout}s"}
            if line is None:
                error = "\n".join(self._stderr[-20:])
                self.close()
                return {"ok": False, "error": "Runtime host exited.", "stderr": error}
            line = line.strip()
            if not line.startswith("{"):
                self.close()
                return {"ok": False, "error": f"Unexpected host output: {line[:200]}"}
            try:
                return json.loads(line)
            except Exception as exc:
                self.close()
                return {"ok": False, "error": f"Invalid host response: {exc}"}


_HOSTS: Dict[str, RuntimeHost] = {}
_HOSTS_LOCK = threading.Lock()


def host(plugin_id: str) -> RuntimeHost:
    with _HOSTS_LOCK:
        instance = _HOSTS.get(plugin_id)
        if instance is None:
            instance = RuntimeHost(plugin_id)
            _HOSTS[plugin_id] = instance
        return instance


def shutdown_host(plugin_id: str) -> None:
    with _HOSTS_LOCK:
        instance = _HOSTS.pop(plugin_id, None)
    if instance is not None:
        instance.close()


def shutdown_hosts() -> None:
    with _HOSTS_LOCK:
        instances = list(_HOSTS.values())
        _HOSTS.clear()
    for instance in instances:
        instance.close()


def run_host(plugin_id: str, request: Dict[str, Any], timeout: int = 30,
             *, persistent: bool = True) -> Dict[str, Any]:
    if persistent:
        return host(plugin_id).request(request, timeout=timeout)
    return _run_host_once(plugin_id, request, timeout=timeout)


def _run_host_once(plugin_id: str, request: Dict[str, Any],
                   timeout: int = 30) -> Dict[str, Any]:
    """One-shot fallback: start, ask, exit (used by tests and diagnostics)."""
    current = current_build(plugin_id)
    if not current:
        raise ValueError("No active runtime.")
    site_packages = str(current.get("site_packages") or "")
    command = _interpreter_command(current) + [
        "-I", "-u", str(host_path()), "--site-packages", site_packages,
    ]
    payload = json.dumps(request, ensure_ascii=False) + "\n"
    try:
        completed = subprocess.run(
            command, input=payload, capture_output=True, text=True,
            timeout=timeout, cwd=str(Path(site_packages).parent.parent),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Runtime host timed out after {timeout}s"}
    for line in reversed(completed.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:
                continue
    return {
        "ok": False,
        "error": "Runtime host produced no JSON response.",
        "stdout": completed.stdout[-8000:],
        "stderr": completed.stderr[-8000:],
    }


def ping(plugin_id: str) -> Dict[str, Any]:
    return run_host(plugin_id, {"id": 1, "method": "ping"})


def import_module(plugin_id: str, module: str) -> Dict[str, Any]:
    return run_host(plugin_id, {"id": 1, "method": "import", "params": {"module": module}})


def call(plugin_id: str, module: str, function: str, args=None, kwargs=None) -> Dict[str, Any]:
    return run_host(plugin_id, {
        "id": 1, "method": "call",
        "params": {"module": module, "function": function,
                   "args": args or [], "kwargs": kwargs or {}},
    })


def execute(plugin_id: str, code: str) -> Dict[str, Any]:
    return run_host(plugin_id, {"id": 1, "method": "exec", "params": {"code": code}})


# ---------------------------------------------------------------------------
# Declaration: runtime.lock.json -> installed runtime
# ---------------------------------------------------------------------------

def ensure(
    plugin_id: str,
    *,
    lock_path: Optional[Path] = None,
    plugin_dir: Optional[Path] = None,
    install: bool = True,
    **install_options: Any,
) -> Dict[str, Any]:
    """Make sure the plugin has a runtime, installing it from its lock.

    Explicit by design: this is never called by ``import``.  A plugin manager
    calls it before loading a plugin, so the user sees "installing runtime"
    instead of an ImportError.
    """
    current = current_build(plugin_id)
    if current and Path(current.get("site_packages") or "").is_dir():
        return {"state": "present", "plugin_id": plugin_id, "current": current}

    candidate = Path(lock_path) if lock_path else None
    if candidate is None:
        candidate = find_lock(Path(plugin_dir) if plugin_dir else plugins_dir() / plugin_id)
    if candidate is None or not candidate.is_file():
        raise FileNotFoundError(
            f"{plugin_id}: no runtime and no {'/'.join(LOCK_NAMES)} "
            f"next to the plugin"
        )
    lock = load_lock(candidate)
    if lock.get("plugin_id") not in ("", plugin_id):
        raise ValueError(
            f"{candidate.name} belongs to {lock.get('plugin_id')!r}, not {plugin_id!r}"
        )
    if not install:
        return {"state": "missing", "plugin_id": plugin_id, "lock": str(candidate)}

    sources: Dict[str, Path] = {}
    search_dirs = [candidate.parent]
    search_dirs.append(Path(plugin_dir) if plugin_dir else plugins_dir() / plugin_id)
    for folder in search_dirs:
        if folder.is_dir():
            for wheel in folder.glob("*.whl"):
                sources.setdefault(wheel.name, wheel)
    current = install_lock(plugin_id, lock, wheel_sources=sources,
                           **install_options)
    return {"state": "installed", "plugin_id": plugin_id,
            "lock": str(candidate), "current": current}


def sbom(plugin_id: str) -> Dict[str, Any]:
    """A bill of materials for the active runtime (wheels, hashes, platform)."""
    current = current_build(plugin_id)
    if not current:
        raise ValueError(f"No active runtime for {plugin_id!r}")
    build_dir = Path(current.get("site_packages") or "").parent
    stored = _read_json(build_dir / "runtime.sbom.json", {})
    if stored:
        return stored
    lock = _read_json(build_dir / "lock.json", {})
    return {
        "format": "qah-runtime-sbom",
        "version": 1,
        "plugin_id": plugin_id,
        "build": current.get("build", ""),
        "created": current.get("updated", ""),
        "python": current.get("python", ""),
        "interpreter": current.get("interpreter", ""),
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "implementation": platform.python_implementation(),
        },
        "wheels": [
            {
                "filename": str(item.get("filename") or ""),
                "sha256": str(item.get("sha256") or ""),
                "size": int(item.get("size") or 0),
            }
            for item in lock.get("wheels") or []
        ],
    }


def export_sbom(plugin_id: str, path: Optional[Path] = None) -> Path:
    payload = sbom(plugin_id)
    target = Path(path) if path else (runtimes_dir() / plugin_id / "runtime.sbom.json")
    _write_json(target, payload)
    return target
