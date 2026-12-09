# Runtime Forge — practical example

Two plugins, two versions of the same package, one machine. This walkthrough
uses `six` because it is tiny; replace it with numpy and the commands are the
same (the wheel is just bigger).

Everything below was run on 2026-12-08 against Runtime Forge 1.1.1.

## 1. Build a wheelhouse

Runtime Forge never downloads by package name: it installs the wheels you give
it, pinned by hash. Build a wheelhouse with pip **once**, on a machine with
network access:

```bash
python -m pip download six==1.16.0 -d wh_a
python -m pip download six==1.17.0 -d wh_b
```

Result:

```text
wh_a/six-1.16.0-py2.py3-none-any.whl   11053 bytes
wh_b/six-1.17.0-py2.py3-none-any.whl   11050 bytes
```

For a real plugin do **not** pass `--no-deps`: pip resolves the transitive
dependencies into the wheelhouse, and then every one of those wheels goes into
the lock. That is the "resolution" step — it is pip's job, not Forge's.

## 2. Lock each runtime

```bash
python runtime_forge_cli.py lock --plugin demo_a \
    --wheels wh_a/*.whl --out a.lock.json

python runtime_forge_cli.py lock --plugin demo_b \
    --wheels wh_b/*.whl --out b.lock.json
```

The lock records the target Python, the wheel tags and the SHA-256:

```json
{
  "plugin_id": "demo_a",
  "build": "20261208-192656-a47e93",
  "previous": "",
  "history": ["20261208-192656-a47e93"]
}
```

## 3. Install

```bash
python runtime_forge_cli.py install a.lock.json --wheel-dir wh_a
python runtime_forge_cli.py install b.lock.json --wheel-dir wh_b
```

Measured on this workstation: **0.10 s** for the `six` wheel (the cost is the
wheel, not Forge). Two installs of `demo_a` give two builds and a history:

```text
$ python runtime_forge_cli.py builds demo_a
["20261208-192701-129e4a", "20261208-192656-a47e93"]

$ python runtime_forge_cli.py rollback demo_a
  "build": "20261208-192656-a47e93",
  "previous": "20261208-192701-129e4a"
```

## 4. Verify

```bash
python runtime_forge_cli.py doctor demo_a
```

```text
"ok": true,
"records": {"checked": 5, "problems": []},
"problems": []
```

`doctor` re-hashes every file listed in `*.dist-info/RECORD`; editing an
installed file turns that into `"problems": ["RECORD modified: ..."]`.

## 5. Use it from a plugin: in-process

```python
from runtime_forge.api import activate

activate("demo_a")          # prepends the runtime site-packages and bin
import six
print(six.__version__)      # 1.16.0
```

```text
activated paths: 2
six 1.16.0
```

`activate()` is idempotent and does not install an import hook. Call it before
the import: Python caches modules in `sys.modules`, so a package already
imported from QAH's `app_packages` stays there.

## 6. Use it from a plugin: two versions at once

A single process cannot hold two different copies of a compiled extension, and
even for pure Python the first import wins. The host is a separate process:

```python
from runtime_forge import forge_core as core

for plugin in ("demo_a", "demo_b"):
    result = core.execute(plugin, "import six; print(six.__version__)")
    print(plugin, "->", result["result"]["stdout"].strip())
```

```text
demo_a -> 1.16.0
demo_b -> 1.17.0
```

Both runtimes are active at the same time, each in its own interpreter. This
is the case `activate()` cannot cover: numpy 1.26 for one plugin and numpy 2.x
for another, in the same QAH session.

## 7. When to use which

| situation | use |
|---|---|
| pure-Python package, one version | `activate()` |
| one compiled version, used by one plugin | `activate()` |
| two plugins need different compiled versions | `call()` / `execute()` (host) |
| code you do not want in QAH's process at all | host |
| plugin must work without touching QAH | host |

## 8. Troubleshooting

| message | meaning | fix |
|---|---|---|
| `No active runtime` | lock not installed for that plugin id | install it |
| `SHA256 mismatch` | wheel changed or cache corrupted | delete the cached wheel, re-lock |
| `lock entry has no sha256` | hand-written lock | rebuild with `lock --wheels` |
| `... is not among the tags of CPython 3.12` | wrong wheel for this interpreter/platform | download the right one |
| `another install is running` | stale `.install.lock` | wait 30 min or delete it |
| `Runtime host timed out` | long `exec` | raise the timeout or run less code |
| `import six` gives the wrong version after `activate` | it was already imported | activate first, or use the host |

## 9. What Forge does not do

- It does not resolve: the lock is the complete list.
- It does not build: no sdist, no `setup.py`, no cargo.
- It is not a sandbox: the host runs as you (files, network, processes).
  Sentinel is the security side.
