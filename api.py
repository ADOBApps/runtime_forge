"""Plugin-facing API for Runtime Forge.

A plugin that ships a ``runtime.lock.json`` can call::

    from runtime_forge.api import activate
    activate("my_plugin")          # prepend its isolated site-packages
    import pydft                   # resolves from the runtime, not QAH

``activate`` must run before the import; it does not install an import hook
(that would change the behaviour of every module in QAH).  For code you do not
want to import into the host, use the JSON-RPC host instead::

    from runtime_forge.api import call
    call("my_plugin", "pydft", "run", [args])
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from . import forge_core as core

__all__ = [
    "available", "current", "site_packages", "bin_dir", "interpreter",
    "activate", "activated", "call", "execute", "install", "host",
    "shutdown",
]


def current(plugin_id: str) -> Optional[Dict[str, Any]]:
    """The active build record, or ``None``."""
    return core.current_build(plugin_id)


def available(plugin_id: str) -> bool:
    """True when the plugin has an active runtime with a site-packages dir."""
    record = current(plugin_id)
    if not record:
        return False
    return Path(record.get("site_packages") or "").is_dir()


def _require(plugin_id: str) -> Dict[str, Any]:
    record = current(plugin_id)
    if not record:
        raise RuntimeError(
            f"No Runtime Forge runtime for {plugin_id!r}. "
            f"Install one with the Runtime Forge tab or "
            f"`runtime_forge_cli install <lock.json>`."
        )
    return record


def site_packages(plugin_id: str) -> Path:
    return Path(_require(plugin_id).get("site_packages") or "")


def bin_dir(plugin_id: str) -> Path:
    return Path(_require(plugin_id).get("bin") or "")


def interpreter(plugin_id: str) -> str:
    record = _require(plugin_id)
    text = str(record.get("interpreter") or "")
    if text:
        return text
    found = core.find_python()
    return str((found or {}).get("executable") or "")


def activate(plugin_id: str, *, with_bin: bool = True) -> List[str]:
    """Prepend the runtime paths to ``sys.path``; returns the paths added.

    Idempotent: paths already present are not duplicated.  Call it before the
    ``import`` that needs the runtime.
    """
    paths = [site_packages(plugin_id)]
    if with_bin:
        paths.append(bin_dir(plugin_id))
    for path in reversed(paths):
        text = str(path)
        if not path.is_dir():
            continue
        if text in sys.path:
            sys.path.remove(text)
        sys.path.insert(0, text)
    # report in the order that matters: site-packages first
    return [str(path) for path in paths if path.is_dir()]


@contextlib.contextmanager
def activated(plugin_id: str) -> Iterator[List[str]]:
    """Temporarily activate a runtime and restore ``sys.path`` afterwards."""
    before = list(sys.path)
    added = activate(plugin_id)
    try:
        yield added
    finally:
        sys.path[:] = before


def install(plugin_id: str, lock_path, **options) -> Dict[str, Any]:
    """Install a lock file (see :func:`forge_core.install_lock`)."""
    lock = core.load_lock(Path(lock_path))
    return core.install_lock(plugin_id, lock, **options)


def call(plugin_id: str, module: str, function: str, args=None, kwargs=None):
    return core.call(plugin_id, module, function, args, kwargs)


def execute(plugin_id: str, code: str):
    return core.execute(plugin_id, code)


def host(plugin_id: str):
    return core.host(plugin_id)


def shutdown(plugin_id: str) -> None:
    core.shutdown_host(plugin_id)
