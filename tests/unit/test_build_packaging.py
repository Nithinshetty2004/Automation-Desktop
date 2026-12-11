import tempfile
import unittest
from pathlib import Path

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.build_helpers.build_nuitka import (
    BYTECODE_THIRD_PARTY_PACKAGES,
    _verify_no_leaked_sources_or_secrets,
    build_nuitka_command,
    default_jobs,
)


class NuitkaPackagingTests(unittest.TestCase):
    def test_distribution_validation_requires_bundled_stylesheet(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            with self.assertRaisesRegex(RuntimeError, "stylesheet is missing or empty"):
                _verify_no_leaked_sources_or_secrets(Path(temporary_directory))

    def test_distribution_validation_accepts_nonempty_bundled_stylesheet(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            qss_path = Path(temporary_directory) / "app" / "ui" / "theme" / "light.qss"
            qss_path.parent.mkdir(parents=True)
            qss_path.write_text("QWidget { color: #000; }\n", encoding="utf-8")

            _verify_no_leaked_sources_or_secrets(Path(temporary_directory))

    def test_default_jobs_uses_4_in_github_actions_and_8_locally(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False):
            os.environ.pop("AUTOMATION_BUILD_JOBS", None)
            self.assertEqual(default_jobs(), 4)
            self.assertEqual(default_jobs(8), 8)
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": ""}, clear=False):
            os.environ.pop("AUTOMATION_BUILD_JOBS", None)
            self.assertEqual(default_jobs(), 8)

    def test_nuitka_command_enables_verbose_logs_bytecode_third_party_and_protects_app_source(self):
        cmd = build_nuitka_command(
            build_dir=Path("build/nuitka"),
            version="1.0.1",
            file_ver="1.0.1.1",
            job_count=4,
            update_cfg_out=Path("build/nuitka/update_config.json"),
            build_meta=Path("build/nuitka/build_meta.json"),
            low_memory=True,
        )
        self.assertIn("--standalone", cmd)
        self.assertIn("--include-package-data=certifi", cmd)
        self.assertIn("--lto=no", cmd)
        self.assertIn("--low-memory", cmd)
        self.assertIn("--jobs=4", cmd)
        self.assertIn("--progress-bar=none", cmd)
        self.assertIn("--show-progress", cmd)
        self.assertIn("--show-scons", cmd)
        self.assertIn("--show-memory", cmd)
        for pkg in ("numpy", "cv2", "playwright", "google", "pydantic"):
            self.assertIn(pkg, BYTECODE_THIRD_PARTY_PACKAGES)
            self.assertIn(f"--noinclude-custom-mode={pkg}:bytecode", cmd)
        # Proprietary application packages must NEVER be downgraded to bytecode
        self.assertNotIn("--noinclude-custom-mode=app:bytecode", cmd)
        self.assertNotIn("--noinclude-custom-mode=automation_engine:bytecode", cmd)


if __name__ == "__main__":
    unittest.main()
