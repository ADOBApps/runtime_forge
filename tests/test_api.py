"""The plugin-facing API: activate, activated, availability."""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime_forge import api, forge_core as core  # noqa: E402
from tests.support import build_demo_wheel  # noqa: E402

PLUGIN = "api_plugin"


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_home = os.environ.get("QAH_HOME")
        os.environ["QAH_HOME"] = str(self.root / "qah")
        core.shutdown_hosts()

    def tearDown(self):
        core.shutdown_hosts()
        sys.modules.pop("demo_pkg", None)
        if self._old_home is None:
            os.environ.pop("QAH_HOME", None)
        else:
            os.environ["QAH_HOME"] = self._old_home
        self.tmp.cleanup()

    def test_not_available(self):
        self.assertFalse(api.available(PLUGIN))
        with self.assertRaises(RuntimeError):
            api.activate(PLUGIN)

    def test_activate_and_import(self):
        wheel = build_demo_wheel(self.root / "wheels")
        lock = core.lock_from_wheels(PLUGIN, [wheel])
        core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})
        self.assertTrue(api.available(PLUGIN))
        added = api.activate(PLUGIN)
        self.assertTrue(added)
        module = importlib.import_module("demo_pkg")
        self.assertEqual(module.VALUE, 42)
        self.assertTrue(str(Path(module.__file__)).startswith(added[0]))

    def test_activated_restores_path(self):
        wheel = build_demo_wheel(self.root / "wheels")
        lock = core.lock_from_wheels(PLUGIN, [wheel])
        core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})
        before = list(sys.path)
        with api.activated(PLUGIN) as added:
            self.assertTrue(added)
            self.assertIn(added[0], sys.path)
        self.assertEqual(sys.path, before)


if __name__ == "__main__":
    unittest.main()
