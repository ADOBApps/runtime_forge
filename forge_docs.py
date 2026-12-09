"""Documentation HTML for Runtime Forge."""

from __future__ import annotations

DOCS_HTML = """
<html><head><style>
body{font-family:'Segoe UI',Arial,sans-serif;font-size:10pt;color:#1f2937}
h1{font-size:17pt;color:#0f172a}h2{font-size:12.5pt;color:#1d4ed8;margin-top:16px}
h3{font-size:11pt;color:#111827;margin-top:12px}
code{background:#f3f4f6;padding:1px 3px}pre{background:#f3f4f6;padding:8px;border:1px solid #e5e7eb}
.warn{color:#b91c1c;font-weight:bold}.muted{color:#6b7280}
</style></head><body>
<h1>Runtime Forge Documentation</h1>
<p class="muted">Isolated per-plugin runtimes, hash-locked wheels, JSON-RPC host.</p>

<h2>1. What this MVP does</h2>
<ul>
<li>Installs pre-built wheels into a per-plugin <code>site-packages</code>.</li>
<li>Stores a lock file with SHA256 hashes and platform tags.</li>
<li>Runs plugin code through a separate JSON-RPC host.</li>
<li>Keeps a build <b>history</b> so rollback is a stack, not a toggle.</li>
<li>Runs a <b>persistent</b> JSON-RPC host (one interpreter per runtime, reused).</li>
<li>Verifies every installed file against the wheel's <code>RECORD</code> in Doctor.</li>
<li>Prunes the wheel cache to a size limit.</li>
<li>Does <b>not</b> run pip, setup.py, sdists, cargo or arbitrary build scripts.</li>
</ul>
<p class="warn">A Python environment is not a security boundary. Use Plugin Sentinel's
sandbox and native inspection for untrusted artifacts.</p>

<h2>2. Runtime layout</h2>
<pre>%USERPROFILE%\\QAH\\runtimes\\&lt;plugin_id&gt;\\
  current.json
  versions\\&lt;build&gt;\\site-packages\\
  versions\\&lt;build&gt;\\bin\\
  versions\\&lt;build&gt;\\lock.json
  versions\\&lt;build&gt;\\build.json</pre>

<h2>3. Lock file</h2>
<pre>{
  "format": "qah-runtime-lock",
  "version": 1,
  "plugin_id": "pydft_plugin",
  "runtime": "python",
  "python": "3.12.5",
  "interpreter": "C:\\\\Python312\\\\python.exe",
  "wheels": [
    {
      "filename": "pydft-0.1.0-py3-none-any.whl",
      "sha256": "...",
      "size": 12345,
      "python_tag": "py3",
      "abi_tag": "none",
      "platform_tag": "any"
    }
  ]
}</pre>
<p>Builds reject wheels whose Python, ABI or platform tags do not match the
selected interpreter/platform. <code>pydft</code> is normally pure Python; if it
needs numpy/scipy, add their platform wheels to the same lock.</p>

<h2>4. Python interpreter</h2>
<p>Runtime Forge probes <code>python3</code>, <code>python</code> and (on Windows)
<code>py -3</code>. QAH's Briefcase Windows bundle often has no
<code>python.exe</code>, so select a portable/system Python interpreter in the
Builder. The runtime is isolated by its own <code>site-packages</code>; the
interpreter itself is shared.</p>

<h2>5. Host protocol</h2>
<p>The host is a persistent process (one per runtime, reused across requests;
a timeout kills and restarts it):</p>
<pre>python -I -u runtime_host.py --site-packages &lt;runtime site-packages&gt;</pre>
<p>Requests are one JSON object per line:</p>
<pre>{"id": 1, "method": "ping"}
{"id": 1, "method": "import", "params": {"module": "pydft"}}
{"id": 1, "method": "call", "params": {"module": "pydft", "function": "add", "args": [1, 2]}}
{"id": 1, "method": "exec", "params": {"code": "result = 6 * 7"}}</pre>
<p>Responses are JSON. Plugin prints are captured and returned in
<code>stdout</code>; they never corrupt the protocol.</p>

<h2>6. Rust and native artifacts</h2>
<p>Rust has no runtime to install. Ship a compiled wheel (maturin) or a prebuilt
binary for each platform. Runtime Forge installs wheels; native binaries should
be placed in the runtime <code>bin</code> or shipped in a wheel. Validate them
with Plugin Sentinel's native scanner; never require cargo on the user machine.</p>

<h2>7. Sentinel integration</h2>
<p>After installation, Runtime Forge registers the build directory with
<code>plugin_sentinel.sentinel_api.watch_path</code> and watches native files in
<code>site-packages</code> when Sentinel is installed. Run the host under
Sentinel's sandbox for behavioural testing.</p>

<h2>8. Plugin API</h2>
<p>A plugin can use its runtime directly; <code>activate()</code> prepends the
runtime <code>site-packages</code> (and <code>bin</code>) to <code>sys.path</code>
once, before the import that needs it:</p>
<pre>from runtime_forge.api import activate
activate("pydft_plugin")
import pydft</pre>
<p>For code that must not be imported into QAH, use the host:
<code>api.call(...)</code>, <code>api.execute(...)</code>, or
<code>api.host(plugin_id)</code>. <code>api.activated()</code> is a context
manager that restores <code>sys.path</code> afterwards.</p>

<h2>9. Declaring the runtime</h2>
<p>Ship <code>runtime.lock.json</code> next to the plugin; the manager installs
it explicitly:</p>
<pre>from runtime_forge.api import ensure
ensure("my_plugin")</pre>
<p>Never install on import. <code>ensure()</code> is idempotent and returns
<code>present</code> or <code>installed</code>. <code>sbom(plugin_id)</code> /
<code>export_sbom()</code> return the bill of materials (wheels + SHA-256 +
platform), also written to the build as <code>runtime.sbom.json</code>.</p>

<h2>10. Practical example: six 1.16 and 1.17 side by side</h2>
<pre>python -m pip download six==1.16.0 -d wh_a
python -m pip download six==1.17.0 -d wh_b
python runtime_forge_cli.py lock --plugin demo_a --wheels wh_a/*.whl --out a.lock.json
python runtime_forge_cli.py install a.lock.json --wheel-dir wh_a
python runtime_forge_cli.py doctor demo_a</pre>
<p>In-process, one runtime:</p>
<pre>from runtime_forge.api import activate
activate("demo_a")
import six                 # 1.16.0</pre>
<p>Two runtimes at once need two processes:</p>
<pre>for plugin in ("demo_a", "demo_b"):
    print(core.execute(plugin, "import six; print(six.__version__)"))

demo_a -&gt; 1.16.0
demo_b -&gt; 1.17.0</pre>
<p>Measured: install of the 11 kB wheel 0.10 s; doctor checks 5 RECORD files;
the first host ping 36 ms, reused &lt; 1 ms. The full walkthrough, including the
wheelhouse and troubleshooting, is in <code>documentation/RUNTIME_FORGE_PRACTICAL.pdf</code>.</p>

<h2>11. Limitations</h2>
<ul>
<li>No dependency resolver; the lock must list all wheels.</li>
<li>Wheels only; no sdists/setup.py builds.</li>
<li>The interpreter is shared; only <code>site-packages</code> is isolated
(a dependency boundary, not a security sandbox).</li>
<li>No automatic Python download yet; choose a portable interpreter on Windows.</li>
<li>Functions return JSON-serializable values or <code>repr()</code>.</li>
<li>Extraction is bounded (per file and total) and refuses absolute paths,
<code>..</code>, drive letters and Windows device names.</li>
</ul>

<h2>12. CLI</h2>
<pre>python runtime_forge_cli.py list
python runtime_forge_cli.py lock --plugin pydft_plugin --wheels *.whl --out pydft.lock.json
python runtime_forge_cli.py install pydft.lock.json --wheel-dir .
python runtime_forge_cli.py doctor pydft_plugin
python runtime_forge_cli.py ping pydft_plugin
python runtime_forge_cli.py import pydft_plugin pydft
python runtime_forge_cli.py call pydft_plugin pydft add --args "[1,2]"
python runtime_forge_cli.py builds pydft_plugin
python runtime_forge_cli.py activate pydft_plugin &lt;build&gt;
python runtime_forge_cli.py rollback pydft_plugin
python runtime_forge_cli.py ensure my_plugin
python runtime_forge_cli.py sbom my_plugin --out runtime.sbom.json
python runtime_forge_cli.py gc --max-mb 2048</pre>

</body></html>
"""
