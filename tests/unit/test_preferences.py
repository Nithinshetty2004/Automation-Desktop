import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core.preferences import PreferencesService, UserPreferences


class PreferencesServiceTests(unittest.TestCase):
    def test_save_round_trip_and_surface_write_errors(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            service = PreferencesService(Path(temp_dir))
            saved = service.save(UserPreferences(accent_color="#4F46E5", ui_theme="modern_glass", default_page_size=100))
            loaded = service.load()
            self.assertEqual(loaded, saved)
            self.assertEqual(loaded.accent_color, "#4F46E5")
            self.assertEqual(loaded.ui_theme, "modern_glass")
            self.assertEqual(loaded.default_page_size, 100)
            self.assertEqual(UserPreferences().ui_theme, "default")

            # Unknown ui_theme normalizes safely back to classic default
            self.assertEqual(UserPreferences(ui_theme="unknown_theme").normalized().ui_theme, "default")

            with mock.patch("app.core.preferences.os.replace", side_effect=PermissionError("read-only")):
                with self.assertRaisesRegex(PermissionError, "read-only"):
                    service.save(UserPreferences(accent_color="#0F766E"))

            self.assertEqual(service.load(), saved)
            self.assertEqual(list(Path(temp_dir).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
