"""The persistent JSON-RPC host: reuse, ping, import, call, exec, timeout."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime_forge import forge_core as core  # noqa: E402
from tests.support import build_demo_wheel  # noqa: E402

PLUGIN = "host_plugin"


class HostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_home = os.environ.get("QAH_HOME")
        os.environ["QAH_HOME"] = str(self.root / "qah")
        core.shutdown_hosts()
        wheel = build_demo_wheel(self.root / "wheels")
        lock = core.lock_from_wheels(PLUGIN, [wheel])
        core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})

    def tearDown(self):
        core.shutdown_hosts()
        if self._old_home is None:
            os.environ.pop("QAH_HOME", None)
        else:
            os.environ["QAH_HOME"] = self._old_home
        self.tmp.cleanup()

    def test_ping_and_reuse(self):
        first = core.run_host(PLUGIN, {"id": 1, "method": "ping"})
        second = core.run_host(PLUGIN, {"id": 2, "method": "ping"})
        self.assertTrue(first["ok"], first)
        self.assertTrue(second["ok"], second)
        self.assertEqual(first["result"]["pid"], second["result"]["pid"])

    def test_import_and_call(self):
        result = core.import_module(PLUGIN, "demo_pkg")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["result"]["file"].endswith("demo_pkg/__init__.py"))
        called = core.call(PLUGIN, "demo_pkg", "add", [2, 3])
        self.assertTrue(called["ok"], called)
        self.assertEqual(called["result"], 5)

    def test_exec(self):
        result = core.execute(PLUGIN, "x = 6 * 7\nprint('hello')")
        self.assertTrue(result["ok"], result)
        payload = result["result"]
        self.assertEqual(payload.get("x"), "42")
        self.assertIn("hello", payload.get("stdout", ""))

    def test_exec_error_is_reported(self):
        result = core.execute(PLUGIN, "raise ValueError('boom')")
        self.assertFalse(result["ok"])
        self.assertIn("boom", result["error"])

    def test_timeout_restarts(self):
        started = time.time()
        result = core.run_host(PLUGIN, {"id": 1, "method": "exec",
                                        "params": {"code": "import time; time.sleep(5)"}},
                               timeout=1)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["error"])
        self.assertLess(time.time() - started, 4)
        again = core.run_host(PLUGIN, {"id": 2, "method": "ping"})
        self.assertTrue(again["ok"], again)

    def test_one_shot(self):
        result = core.run_host(PLUGIN, {"id": 1, "method": "ping"}, persistent=False)
        self.assertTrue(result["ok"], result)

    def test_no_runtime(self):
        with self.assertRaises(ValueError):
            core.ping("unknown_plugin")


if __name__ == "__main__":
    unittest.main()
