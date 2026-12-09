import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core.data_location import (
    APP_FOLDER_MODE,
    DEFAULT_FOLDER_MODE,
    DataLocationService,
)


class DataLocationServiceTests(unittest.TestCase):
    def test_first_packaged_start_copies_default_data_and_updates_to_install_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            install = root / "install"
            legacy = root / "LocalAppData" / "Automation" / "data"
            (legacy / "logs").mkdir(parents=True)
            (legacy / ".env").write_text("SYSTEM_ID=SYS-01\n", encoding="utf-8")
            (legacy / "logs" / "app.log").write_text("prior log\n", encoding="utf-8")
            (legacy.parent / "updates").mkdir()
            (legacy.parent / "updates" / "installer.exe").write_bytes(b"installer")
            service = DataLocationService(install)

            with mock.patch("app.core.data_location.is_frozen", return_value=True), \
                 mock.patch("app.core.data_location.default_user_data_dir", return_value=legacy):
                selected_home = service.initialize()

            self.assertEqual(selected_home, (install / "data").resolve())
            self.assertEqual(service.load_mode(), APP_FOLDER_MODE)
            self.assertEqual((selected_home / ".env").read_text(encoding="utf-8"), "SYSTEM_ID=SYS-01\n")
            self.assertEqual((selected_home / "logs" / "app.log").read_text(encoding="utf-8"), "prior log\n")
            self.assertEqual((selected_home / "updates" / "installer.exe").read_bytes(), b"installer")
            self.assertTrue((legacy / ".env").is_file())

    def test_changing_mode_copies_data_preserves_conflicts_and_saves_choice(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            install = root / "install"
            current_home = install / "data"
            default_home = root / "default" / "Automation" / "data"
            (current_home / "downloads").mkdir(parents=True)
            (current_home / ".env").write_text("SYSTEM_ID=SYS-01\n", encoding="utf-8")
            (current_home / "downloads" / "new.pdf").write_bytes(b"new")
            (current_home / "updates").mkdir()
            (current_home / "updates" / "update.exe").write_bytes(b"update")
            default_home.mkdir(parents=True)
            (default_home / ".env").write_text("SYSTEM_ID=SYS-02\n", encoding="utf-8")
            service = DataLocationService(install)
            service.config_path.write_text(json.dumps({"mode": APP_FOLDER_MODE}), encoding="utf-8")

            with mock.patch(
                "app.core.data_location.default_user_data_dir",
                return_value=default_home,
            ):
                target, result = service.change_mode(DEFAULT_FOLDER_MODE, current_home)

            self.assertEqual(target, default_home)
            self.assertEqual(service.load_mode(), DEFAULT_FOLDER_MODE)
            self.assertEqual((target / ".env").read_text(encoding="utf-8"), "SYSTEM_ID=SYS-02\n")
            self.assertEqual((target / "downloads" / "new.pdf").read_bytes(), b"new")
            self.assertEqual((default_home / "updates" / "update.exe").read_bytes(), b"update")
            self.assertEqual(result.copied_files, 2)
            self.assertEqual(result.preserved_conflicts, 1)
            backups = list((target / "migration-backups").glob("*/.env"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "SYSTEM_ID=SYS-01\n")


if __name__ == "__main__":
    unittest.main()
