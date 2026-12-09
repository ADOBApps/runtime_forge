"""Wheel tag compatibility: the matrix that decides if a runtime can work."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime_forge import forge_core as core  # noqa: E402


class TagTest(unittest.TestCase):
    def test_pure_python(self):
        ok, reason = core.wheel_compatible("demo-1.0-py3-none-any.whl", "3.12.5")
        self.assertTrue(ok, reason)
        ok, _ = core.wheel_compatible("demo-1.0-py2.py3-none-any.whl", "3.12.5")
        self.assertTrue(ok)

    def test_wrong_python(self):
        ok, _ = core.wheel_compatible("demo-1.0-cp39-cp39-manylinux1_x86_64.whl", "3.12.5")
        self.assertFalse(ok)

    def test_bad_filename(self):
        ok, _ = core.wheel_compatible("demo.whl", "3.12.5")
        self.assertFalse(ok)

    def _manual(self, filename, version, system, machine):
        with mock.patch.object(core, "supported_tags", return_value=None), \
             mock.patch.object(core.platform, "system", return_value=system), \
             mock.patch.object(core.platform, "machine", return_value=machine):
            return core.wheel_compatible(filename, version)

    def test_windows_binary_wheel(self):
        ok, reason = self._manual("demo-1.0-cp312-cp312-win_amd64.whl", "3.12.5",
                                  "Windows", "AMD64")
        self.assertTrue(ok, reason)

    def test_windows_wrong_arch(self):
        ok, _ = self._manual("demo-1.0-cp312-cp312-win32.whl", "3.12.5",
                             "Windows", "AMD64")
        self.assertFalse(ok)

    def test_windows_wrong_abi(self):
        ok, _ = self._manual("demo-1.0-cp39-cp39-win_amd64.whl", "3.12.5",
                             "Windows", "AMD64")
        self.assertFalse(ok)

    def test_macos_arm64(self):
        ok, reason = self._manual("demo-1.0-cp312-cp312-macosx_11_0_arm64.whl",
                                  "3.12.5", "Darwin", "arm64")
        self.assertTrue(ok, reason)
        ok, _ = self._manual("demo-1.0-cp312-cp312-macosx_11_0_x86_64.whl",
                             "3.12.5", "Darwin", "arm64")
        self.assertFalse(ok)

    def test_macos_universal2(self):
        ok, reason = self._manual("demo-1.0-cp312-cp312-macosx_10_9_universal2.whl",
                                  "3.12.5", "Darwin", "arm64")
        self.assertTrue(ok, reason)

    def test_linux_manylinux(self):
        ok, reason = self._manual(
            "demo-1.0-cp312-cp312-manylinux_2_17_x86_64.whl", "3.12.5",
            "Linux", "x86_64")
        self.assertTrue(ok, reason)

    def test_linux_musl_rejected_on_glibc(self):
        with mock.patch.object(core, "_is_musl", return_value=False):
            ok, _ = self._manual(
                "demo-1.0-cp312-cp312-musllinux_1_1_x86_64.whl", "3.12.5",
                "Linux", "x86_64")
        self.assertFalse(ok)

    def test_abi3_older_cpython(self):
        ok, reason = self._manual("demo-1.0-cp38-abi3-win_amd64.whl", "3.12.5",
                                  "Windows", "AMD64")
        self.assertTrue(ok, reason)


if __name__ == "__main__":
    unittest.main()
