# Runtime Forge

**Per-plugin Python environments for QAH**: hash-locked wheels, one
`site-packages` per plugin, a persistent JSON-RPC host, build history and
rollback.

Runtime Forge is a *dependency* tool. It lets two plugins use different
versions of numpy, scipy or pydft without touching QAH's shared
`app_packages`, and it makes those environments reproducible (every wheel is
pinned by SHA-256).

It is **not** a security sandbox: the host runs with your user permissions and
can read files, use the network and start processes. Sentinel is the security
side; Forge provides integrity (pinned hashes, HTTPS, bounded extraction) and
the audit hook Sentinel watches.

## Why

QAH ships one fixed set of packages. The moment two plugins need different
versions of a compiled dependency, you either pin everyone to one version,
freeze the host, or refuse the plugin. A per-plugin runtime removes the
conflict, and the separate interpreter is the only way to have two
C-extension versions at once — one Python process cannot.

## Quick start

**UI** — Plugins → Runtime Forge: pick the plugin id and interpreter, add the
wheels, *Build lock*, *Install runtime*. Runtimes can be doctored, rolled back
and removed from the first tab.

**CLI**

```bash
python runtime_forge_cli.py lock --plugin pydft_plugin --wheels *.whl --out pydft.lock.json
python runtime_forge_cli.py install pydft.lock.json --wheel-dir .
python runtime_forge_cli.py doctor pydft_plugin
python runtime_forge_cli.py ping pydft_plugin
python runtime_forge_cli.py gc --max-mb 2048
```

**From a plugin**

```python
from runtime_forge.api import activate
activate("pydft_plugin")      # prepend its site-packages (and bin)
import pydft                  # resolves from the runtime, not QAH

# or run code without importing it into QAH:
from runtime_forge.api import call
call("pydft_plugin", "pydft", "run", [args])
```

`activate()` is idempotent; `api.activated()` restores `sys.path` when the
block ends.

## Worked example

```bash
python -m pip download six==1.16.0 -d wh_a
python -m pip download six==1.17.0 -d wh_b
python runtime_forge_cli.py lock --plugin demo_a --wheels wh_a/*.whl --out a.lock.json
python runtime_forge_cli.py install a.lock.json --wheel-dir wh_a

python -c "from runtime_forge.api import activate; activate('demo_a'); import six; print(six.__version__)"
# 1.16.0
```

Two runtimes can be active at once, each in its own interpreter:

```text
demo_a -> 1.16.0
demo_b -> 1.17.0
```

The full walkthrough (wheelhouse, lock, install, doctor, rollback, the
two-version host, troubleshooting) is in
[`documentation/RUNTIME_FORGE_PRACTICAL.pdf`](documentation/RUNTIME_FORGE_PRACTICAL.pdf).

## Declaring the runtime

A plugin ships `runtime.lock.json` next to its `__init__.py` (and the wheels, or
URLs in the lock). The plugin manager can then install it explicitly:

```python
from runtime_forge.api import ensure
ensure("my_plugin")     # installs from runtime.lock.json if missing
```

`ensure()` is never called by `import`: installing is an explicit step, so the
user sees it instead of an ImportError.

## Bill of materials

Every build records its wheels and hashes; export the SBOM for a paper or a
cluster node:

```bash
python runtime_forge_cli.py sbom my_plugin --out runtime.sbom.json
```

## Guarantees

| rule | detail |
|---|---|
| hash pinned | every lock entry needs a SHA-256; a mismatch aborts the install |
| HTTPS only | `file://` needs `allow_file=True`, plain HTTP is refused |
| bounded download | size cap (512 MB default), temp file + atomic replace |
| bounded extraction | per-file and total limits; absolute paths, `..`, drive letters, Windows device names and duplicate entries are rejected |
| staged install | build in `versions/.<id>.tmp`, then rename; one install per plugin (lock file) |
| history | every build is kept; rollback walks the history |
| verified | Doctor re-hashes every file listed in `*.dist-info/RECORD` |
| cached | wheels are cached and pruned to a size limit |

## Layout

```text
~/QAH/runtimes/<plugin_id>/
  current.json            active build, previous, history
  versions/<build>/
    site-packages/
    bin/
    lock.json
    build.json
```

## Lock file

```json
{
  "format": "qah-runtime-lock",
  "version": 1,
  "plugin_id": "pydft_plugin",
  "python": "3.12.5",
  "wheels": [
    {"filename": "pydft-0.1.0-py3-none-any.whl", "sha256": "…",
     "python_tag": "py3", "abi_tag": "none", "platform_tag": "any"}
  ]
}
```

Wheels are checked against the interpreter version **and** the machine's tags
(`packaging.tags` when available, with a manual fallback that understands
`win_amd64`, `macosx_*_arm64`/`universal2`, `manylinux` and `musllinux`).

## Host protocol

One JSON object per line, one persistent process per runtime:

```json
{"id": 1, "method": "ping"}
{"id": 1, "method": "import", "params": {"module": "pydft"}}
{"id": 1, "method": "call", "params": {"module": "pydft", "function": "add", "args": [1, 2]}}
{"id": 1, "method": "exec", "params": {"code": "result = 6 * 7"}}
```

Requests time out and restart the host; plugin prints are captured into the
response, so they never corrupt the protocol. `exec` is arbitrary code by
design — the GUI asks before running it.

## Limitations

- no dependency resolver: the lock must list every wheel;
- wheels only: no sdists, `setup.py` or cargo;
- the interpreter is shared; only `site-packages` is isolated;
- no automatic Python download: choose a portable interpreter on Windows;
- the host is not sandboxed (see the note at the top).

## Tests

```bash
python -m unittest discover -s tests -v
```

Covers the tag matrix (Windows/macOS/Linux, ABI, musl), zip-slip and the size
caps, hash mismatch, install/history/rollback, Doctor's RECORD check, the
persistent host (reuse, timeout, restart) and the plugin API.
