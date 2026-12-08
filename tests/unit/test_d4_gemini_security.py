import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox  # noqa: E402

from app.core import access  # noqa: E402
from app.core.applog import AppLogger, LogQuery  # noqa: E402
from app.core.controller import Controller  # noqa: E402
from app.core.env_service import AuthorizationError, EnvService  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


class GeminiApiKeyProtectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.env_path = self.home / ".env"
        self.example_path = ROOT / "config" / ".env.example"
        self.backups_dir = self.home / "backups"
        self.logs_dir = self.home / "logs"

        self.now = [0.0]
        self.access_data = {
            "admin": access.hash_code("ADMN-1111-2222-3333"),
            "master": access.hash_code("MAST-AAAA-BBBB-CCCC"),
            "systems": {"SYS-01": access.hash_code("KEY1-AAAA-BBBB")},
        }
        self.session = access.AccessSession(
            access.LocalBackend(self.access_data),
            timeout_s=300,
            clock=lambda: self.now[0],
        )
        self.logger = AppLogger(self.logs_dir / "app.log", logs_dir=self.logs_dir, env_path=self.env_path)
        self.svc = EnvService(
            self.env_path,
            example_path=self.example_path,
            backups_dir=self.backups_dir,
            access_session=self.session,
            logger=self.logger,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_backend_allows_first_time_add_and_blocks_unauthorized_modify_replace_clear_delete(self):
        # Empty initial GEMINI_API_KEY: first-time add succeeds without unlock
        self.env_path.write_text("PORTAL_USERNAME='u'\nSYSTEM_ID='SYS-01'\nGEMINI_API_KEY=''\n", encoding="utf-8")
        doc = self.svc.load()
        self.svc.save_now(doc, {**doc.values, "GEMINI_API_KEY": "AIzaFirstTimeKey1234567890"})
        self.assertEqual(self.svc.load().values["GEMINI_API_KEY"], "AIzaFirstTimeKey1234567890")

        # Save unrelated key while locked -> preserves existing GEMINI_API_KEY cleanly
        doc2 = self.svc.load()
        self.svc.save_now(doc2, {**doc2.values, "MAX_DEEDS": "99"})
        self.assertEqual(self.svc.load().values["GEMINI_API_KEY"], "AIzaFirstTimeKey1234567890")

        # Unauthorized modify/replace/clear/delete must fail even if Admin (SYSTEM_ID) is unlocked
        self.assertTrue(self.session.unlock(access.Level.ADMIN, "ADMN-1111-2222-3333"))
        doc3 = self.svc.load()
        with self.assertRaises(AuthorizationError):
            self.svc.prepare_save(doc3, {**doc3.values, "GEMINI_API_KEY": "AIzaReplacedKey1234567890"})
        with self.assertRaises(AuthorizationError):
            self.svc.prepare_save(doc3, {**doc3.values, "GEMINI_API_KEY": ""})
        with self.assertRaises(AuthorizationError):
            self.svc.prepare_save(doc3, doc3.values, removed_keys={"GEMINI_API_KEY"})

        # System Access Key authorizes replace & clear
        self.assertTrue(self.session.unlock(access.Level.SYSTEM, "KEY1-AAAA-BBBB", system_id="SYS-01"))
        self.svc.save_now(doc3, {**doc3.values, "GEMINI_API_KEY": "AIzaUpdatedKey1234567890"})
        self.assertEqual(self.svc.load().values["GEMINI_API_KEY"], "AIzaUpdatedKey1234567890")

        # After 5-minute idle expiration, modifications fail again until unlocked with System/Master key
        self.now[0] += 301.0
        doc4 = self.svc.load()
        with self.assertRaises(AuthorizationError):
            self.svc.prepare_save(doc4, {**doc4.values, "GEMINI_API_KEY": ""})

        self.assertTrue(self.session.unlock(access.Level.MASTER, "MAST-AAAA-BBBB-CCCC"))
        self.svc.save_now(doc4, doc4.values, removed_keys={"GEMINI_API_KEY"})
        self.assertNotIn("GEMINI_API_KEY", self.svc.load().values)

        # Verify plaintext keys never appeared anywhere in centralized logs
        for entry in self.logger.service.query(LogQuery()):
            self.assertNotIn("AIzaFirstTimeKey1234567890", entry.message)
            self.assertNotIn("AIzaUpdatedKey1234567890", entry.message)

    def test_ui_masked_reveal_copy_lock_timeout_and_close_protection(self):
        self.env_path.write_text(
            "PORTAL_USERNAME='u1'\nSYSTEM_ID='SYS-01'\nGEMINI_API_KEY='AIzaSecretUiKey987654321'\n",
            encoding="utf-8",
        )
        ctl = Controller(Paths(self.home))
        win = MainWindow(ctl=ctl, access_session=self.session)
        try:
            row = win.env_tab._rows["GEMINI_API_KEY"]
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Password)
            self.assertTrue(row.widget.isReadOnly())
            self.assertEqual(row.lock_badge.text(), "Locked")

            # Unauthorized Show attempt (wrong key) keeps masked & read-only
            with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("WRONG-KEY", True)), \
                 mock.patch("app.ui.env_tab.QMessageBox.warning"):
                row.toggle_btn.click()
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Password)
            self.assertFalse(row.toggle_btn.isChecked())

            # Unauthorized Copy attempt leaves clipboard unchanged
            QApplication.clipboard().setText("unchanged")
            with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("WRONG-KEY", True)), \
                 mock.patch("app.ui.env_tab.QMessageBox.warning"):
                row.copy_btn.click()
            self.assertEqual(QApplication.clipboard().text(), "unchanged")

            # Authorized Show with System Access Key reveals key & unlocks edit
            with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("KEY1-AAAA-BBBB", True)):
                row.toggle_btn.click()
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Normal)
            self.assertFalse(row.widget.isReadOnly())
            self.assertEqual(row.lock_badge.text(), "Unlocked")

            # Copy succeeds while unlocked
            row.copy_btn.click()
            self.assertEqual(QApplication.clipboard().text(), "AIzaSecretUiKey987654321")

            # Edit while unlocked, then manual Lock -> immediately masks and reverts edit
            row.widget.setText("AIzaModifiedPending123456")
            row.lock_btn.click()
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Password)
            self.assertTrue(row.widget.isReadOnly())
            self.assertEqual(row.widget.text(), "AIzaSecretUiKey987654321")
            self.assertEqual(row.lock_badge.text(), "Locked")

            # Unlock via Master Key -> 5-minute idle expiration re-masks automatically
            with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("MAST-AAAA-BBBB-CCCC", True)):
                row.lock_btn.click()
                row.toggle_btn.click()
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Normal)
            self.now[0] += 305.0
            win.env_tab.sync_access_state()
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Password)
            self.assertTrue(row.widget.isReadOnly())

            # Close immediately locks & masks
            with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("KEY1-AAAA-BBBB", True)):
                row.lock_btn.click()
                row.toggle_btn.click()
            self.assertTrue(self.session.has(access.Level.SYSTEM))
            win.close()
            self.assertFalse(self.session.has(access.Level.SYSTEM))
            self.assertEqual(row.widget.echoMode(), QLineEdit.EchoMode.Password)
        finally:
            win.timer.stop()
            win.files_tab.shutdown()
            win.updates_tab.shutdown()
            win.safe_restart.shutdown()
            win.close()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
