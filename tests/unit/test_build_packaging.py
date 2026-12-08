import tempfile
import unittest
from pathlib import Path

from scripts.build_helpers.build_nuitka import _verify_no_leaked_sources_or_secrets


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


if __name__ == "__main__":
    unittest.main()
