"""Install, verify, rollback, extract safety and the wheel cache."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime_forge import forge_core as core  # noqa: E402
from tests.support import build_demo_wheel, build_raw_wheel  # noqa: E402

PLUGIN = "demo_plugin"


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_home = os.environ.get("QAH_HOME")
        os.environ["QAH_HOME"] = str(self.root / "qah")
        core.shutdown_hosts()

    def tearDown(self):
        core.shutdown_hosts()
        if self._old_home is None:
            os.environ.pop("QAH_HOME", None)
        else:
            os.environ["QAH_HOME"] = self._old_home
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def _lock(self, wheel: Path, plugin: str = PLUGIN, **overrides) -> dict:
        lock = core.lock_from_wheels(plugin, [wheel])
        lock.update(overrides)
        return lock

    def _install(self, version: str = "1.0"):
        wheel = build_demo_wheel(self.root / "wheels", version)
        return core.install_lock(PLUGIN, self._lock(wheel),
                                 wheel_sources={wheel.name: wheel})

    # -- install ---------------------------------------------------------
    def test_install_layout(self):
        current = self._install()
        site = Path(current["site_packages"])
        self.assertTrue((site / "demo_pkg" / "__init__.py").is_file())
        self.assertTrue((site / "demo_pkg-1.0.dist-info" / "RECORD").is_file())
        self.assertEqual(current["wheels"], ["demo_pkg-1.0-py3-none-any.whl"])
        self.assertEqual(current["history"], [current["build"]])
        self.assertEqual(core.current_build(PLUGIN)["build"], current["build"])

    def test_build_ids_are_unique(self):
        first = self._install()
        second = self._install()
        self.assertNotEqual(first["build"], second["build"])

    def test_history_and_rollback(self):
        first = self._install()
        second = self._install()
        self.assertEqual(core.current_build(PLUGIN)["history"][0], second["build"])
        back = core.rollback(PLUGIN)
        self.assertEqual(back["build"], first["build"])
        forward = core.rollback(PLUGIN)
        self.assertEqual(forward["build"], second["build"])

    def test_checksum_mismatch(self):
        wheel = build_demo_wheel(self.root / "wheels")
        lock = self._lock(wheel)
        lock["wheels"][0]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})
        self.assertIsNone(core.current_build(PLUGIN))

    def test_sha_required(self):
        wheel = build_demo_wheel(self.root / "wheels")
        lock = self._lock(wheel)
        lock["wheels"][0]["sha256"] = ""
        with self.assertRaises(ValueError):
            core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})

    def test_invalid_plugin_id(self):
        with self.assertRaises(ValueError):
            core.runtime_root("../escape")

    def test_activate_rejects_missing_build(self):
        self._install()
        with self.assertRaises(ValueError):
            core.activate_build(PLUGIN, "nope")

    # -- extraction safety ----------------------------------------------
    def _raw_install(self, entries: dict, name="evil-1.0-py3-none-any.whl"):
        wheel = build_raw_wheel(self.root / name, entries)
        lock = {
            "format": "qah-runtime-lock", "plugin_id": PLUGIN, "python": "3.12",
            "wheels": [{"filename": wheel.name, "sha256": core.sha256_file(wheel)}],
        }
        return core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})

    def test_zip_slip_rejected(self):
        with self.assertRaises(ValueError):
            self._raw_install({"../escape.txt": b"x", "evil/__init__.py": b""})
        self.assertFalse((self.root / "qah" / "runtimes" / PLUGIN / "escape.txt").exists())

    def test_absolute_path_rejected(self):
        with self.assertRaises(ValueError):
            self._raw_install({"/etc/passwd": b"x"})

    def test_drive_letter_rejected(self):
        with self.assertRaises(ValueError):
            self._raw_install({"C:/x.txt": b"x"})

    def test_device_name_rejected(self):
        with self.assertRaises(ValueError):
            self._raw_install({"evil/NUL.txt": b"x"})

    def test_duplicate_rejected(self):
        wheel = build_raw_wheel(self.root / "dup-1.0-py3-none-any.whl", {
            "dup/__init__.py": b"", "dup/__init__.py": b"",  # same key, one entry
        })
        # zipfile cannot repeat a name with writestr in a dict; build manually
        import zipfile
        path = self.root / "dup-1.0-py3-none-any.whl"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("dup/__init__.py", b"a")
            archive.writestr("dup/__init__.py", b"b")
        lock = {"format": "qah-runtime-lock", "plugin_id": PLUGIN, "python": "3.12",
                "wheels": [{"filename": path.name, "sha256": core.sha256_file(path)}]}
        with self.assertRaises(ValueError):
            core.install_lock(PLUGIN, lock, wheel_sources={path.name: path})

    def test_file_size_cap(self):
        wheel = build_raw_wheel(self.root / "big-1.0-py3-none-any.whl",
                                {"big/__init__.py": b"x" * 4096})
        site = self.root / "site"
        bin_dir = self.root / "bin"
        site.mkdir(); bin_dir.mkdir()
        with self.assertRaises(ValueError):
            core._safe_extract_wheel(wheel, site, bin_dir, max_file=1024)

    def test_total_size_cap(self):
        wheel = build_raw_wheel(self.root / "many-1.0-py3-none-any.whl", {
            f"many/f{i}.txt": b"x" * 600 for i in range(4)})
        site = self.root / "site2"
        bin_dir = self.root / "bin2"
        site.mkdir(); bin_dir.mkdir()
        with self.assertRaises(ValueError):
            core._safe_extract_wheel(wheel, site, bin_dir, max_total=1500)

    # -- doctor ----------------------------------------------------------
    def test_doctor_ok_then_modified(self):
        current = self._install()
        self.assertTrue(core.doctor(PLUGIN)["ok"])
        target = Path(current["site_packages"]) / "demo_pkg" / "__init__.py"
        target.write_text("VALUE = 0\n")
        report = core.doctor(PLUGIN)
        self.assertFalse(report["ok"])
        self.assertTrue(any("modified" in problem for problem in report["problems"]))

    # -- download rules --------------------------------------------------
    def test_download_schemes(self):
        with self.assertRaises(ValueError):
            core.download_wheel("http://example.org/x.whl", self.root / "x.whl")
        source = self.root / "local.whl"
        source.write_bytes(b"abc")
        with self.assertRaises(ValueError):
            core.download_wheel(f"file://{source}", self.root / "y.whl")
        copied = core.download_wheel(f"file://{source}", self.root / "z.whl",
                                     allow_file=True)
        self.assertEqual(copied.read_bytes(), b"abc")

    def test_download_size_cap(self):
        source = self.root / "big.whl"
        source.write_bytes(b"x" * 2048)
        with self.assertRaises(ValueError):
            core.download_wheel(f"file://{source}", self.root / "big-copy.whl",
                                allow_file=True, max_bytes=1024)

    # -- cache -----------------------------------------------------------
    def test_cache_prune(self):
        cache = core.wheel_cache_dir()
        for index in range(4):
            (cache / f"w{index}.whl").write_bytes(b"x" * (1024 * 1024))
        removed = core.prune_wheel_cache(2)
        self.assertGreaterEqual(removed, 2)
        self.assertLessEqual(core.wheel_cache_size_mb(), 2.1)

    def test_lock_rejects_foreign_plugin(self):
        wheel = build_demo_wheel(self.root / "wheels")
        lock = self._lock(wheel, plugin="other_plugin")
        with self.assertRaises(ValueError):
            core.install_lock(PLUGIN, lock, wheel_sources={wheel.name: wheel})


if __name__ == "__main__":
    unittest.main()
