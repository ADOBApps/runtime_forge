"""ensure() from runtime.lock.json, and the runtime SBOM."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime_forge import api, forge_core as core  # noqa: E402
from tests.support import build_demo_wheel  # noqa: E402

PLUGIN = "demo_plugin"


class EnsureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_home = os.environ.get("QAH_HOME")
        os.environ["QAH_HOME"] = str(self.root / "qah")
        core.shutdown_hosts()
        self.plugin_dir = core.plugins_dir() / PLUGIN
        self.plugin_dir.mkdir(parents=True)
        self.wheel = build_demo_wheel(self.plugin_dir)
        lock = core.lock_from_wheels(PLUGIN, [self.wheel])
        (self.plugin_dir / "runtime.lock.json").write_text(json.dumps(lock))

    def tearDown(self):
        core.shutdown_hosts()
        if self._old_home is None:
            os.environ.pop("QAH_HOME", None)
        else:
            os.environ["QAH_HOME"] = self._old_home
        self.tmp.cleanup()

    def test_ensure_installs_then_present(self):
        first = core.ensure(PLUGIN)
        self.assertEqual(first["state"], "installed")
        self.assertTrue(Path(first["current"]["site_packages"]).is_dir())
        second = core.ensure(PLUGIN)
        self.assertEqual(second["state"], "present")
        self.assertEqual(second["current"]["build"], first["current"]["build"])

    def test_ensure_without_lock(self):
        (self.plugin_dir / "runtime.lock.json").unlink()
        with self.assertRaises(FileNotFoundError):
            core.ensure(PLUGIN)

    def test_ensure_foreign_lock(self):
        lock = json.loads((self.plugin_dir / "runtime.lock.json").read_text())
        lock["plugin_id"] = "other_plugin"
        (self.plugin_dir / "runtime.lock.json").write_text(json.dumps(lock))
        with self.assertRaises(ValueError):
            core.ensure(PLUGIN)

    def test_ensure_explicit_lock(self):
        explicit = self.root / "elsewhere.json"
        explicit.write_text((self.plugin_dir / "runtime.lock.json").read_text())
        (self.plugin_dir / "runtime.lock.json").unlink()
        result = core.ensure(PLUGIN, lock_path=explicit,
                             plugin_dir=self.plugin_dir)
        self.assertEqual(result["state"], "installed")

    def test_sbom(self):
        core.ensure(PLUGIN)
        payload = core.sbom(PLUGIN)
        self.assertEqual(payload["plugin_id"], PLUGIN)
        self.assertEqual(len(payload["wheels"]), 1)
        self.assertRegex(payload["wheels"][0]["sha256"], r"^[0-9a-f]{64}$")
        self.assertIn("system", payload["platform"])
        # the install writes it into the build
        build = Path(payload.get("build") or core.current_build(PLUGIN)["build"])
        self.assertTrue((core.runtime_root(PLUGIN) / "versions" / build /
                         "runtime.sbom.json").is_file())

    def test_export_sbom(self):
        core.ensure(PLUGIN)
        out = self.root / "sbom.json"
        path = core.export_sbom(PLUGIN, out)
        self.assertEqual(path, out)
        self.assertEqual(json.loads(out.read_text())["plugin_id"], PLUGIN)

    def test_api_version(self):
        self.assertTrue(api.API_VERSION)
        self.assertEqual(api.API_VERSION, core.API_VERSION)

    def test_api_ensure(self):
        self.assertEqual(api.ensure(PLUGIN)["state"], "installed")


if __name__ == "__main__":
    unittest.main()
