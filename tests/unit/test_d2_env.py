import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.core import access  # noqa: E402
from app.core.applog import AppLogger  # noqa: E402
from app.core.env_service import (  # noqa: E402
    AuthorizationError,
    EnvService,
    EnvValidationError,
    ExternalModificationError,
    FieldType,
    chrome_restart_required,
)
from app.core.files import BackupError, list_backups  # noqa: E402


SAMPLE_ENV = (
    "# Top comment\n"
    "PORTAL_USERNAME='user1'\n"
    "PORTAL_PASSWORD='secret1'\n"
    "\n"
    "# Run settings\n"
    'AUTO_SUBMIT= "true"\n'
    'MAX_DEEDS="50"\n'
    "ONLY_VOLUMES=1,2\n"
    'LIST_ORDER="P,I"\n'
    "ON_VOLUME_FAILURE=stop # keep inline comment\n"
    "CUSTOM_UNKNOWN_KEY='keep-me'\n"
    "SYSTEM_ID=SYS-01\n"
)


class EnvServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.env_path = self.home / ".env"
        self.env_path.write_text(SAMPLE_ENV, encoding="utf-8")
        self.example_path = ROOT / "config" / ".env.example"
        self.backups_dir = self.home / "backups"
        self.logger = AppLogger(self.home / "logs" / "app.log")
        self.access_data = {
            "admin": access.hash_code("ADMN-1111-2222-3333"),
            "master": access.hash_code("MAST-AAAA-BBBB-CCCC"),
            "systems": {"SYS-01": access.hash_code("KEY1-AAAA-BBBB")},
        }
        self.now = [0.0]
        self.session = access.AccessSession(
            access.LocalBackend(self.access_data),
            timeout_s=300,
            clock=lambda: self.now[0],
        )
        self.svc = EnvService(
            env_path=self.env_path,
            example_path=self.example_path,
            backups_dir=self.backups_dir,
            access_session=self.session,
            logger=self.logger,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_parse_schema_types(self):
        schema = self.svc.schema()
        self.assertEqual(schema["AUTO_SUBMIT"].field_type, FieldType.BOOL)
        self.assertEqual(schema["MAX_DEEDS"].field_type, FieldType.INT)
        self.assertEqual(schema["ON_VOLUME_FAILURE"].field_type, FieldType.ENUM)
        self.assertEqual(schema["ONLY_VOLUMES"].field_type, FieldType.LIST)
        self.assertEqual(schema["LIST_ORDER"].field_type, FieldType.LIST)
        self.assertTrue(schema["PORTAL_PASSWORD"].is_secret)

    def test_save_preserves_comments_blank_lines_order_and_unknown_keys(self):
        doc = self.svc.load()
        vals = dict(doc.values)
        vals["MAX_DEEDS"] = "75"
        vals["AUTO_SUBMIT"] = "false"
        vals["ON_VOLUME_FAILURE"] = "continue"
        vals["CUSTOM_UNKNOWN_KEY"] = "updated-unknown"

        backup, changes, _ = self.svc.save_now(doc, vals)
        self.assertIsNotNone(backup)
        self.assertTrue(backup.is_file())

        saved = self.env_path.read_text(encoding="utf-8")
        lines = saved.splitlines()
        self.assertEqual(lines[0], "# Top comment")
        self.assertEqual(lines[1], "PORTAL_USERNAME='user1'")
        self.assertEqual(lines[3], "")
        self.assertEqual(lines[4], "# Run settings")
        self.assertEqual(lines[5], 'AUTO_SUBMIT= "false"')
        self.assertEqual(lines[6], 'MAX_DEEDS="75"')
        self.assertEqual(lines[9], "ON_VOLUME_FAILURE=continue # keep inline comment")
        self.assertEqual(lines[10], "CUSTOM_UNKNOWN_KEY='updated-unknown'")
        self.assertEqual(lines[11], "SYSTEM_ID=SYS-01")
        self.assertEqual({c.key for c in changes}, {"MAX_DEEDS", "AUTO_SUBMIT", "ON_VOLUME_FAILURE", "CUSTOM_UNKNOWN_KEY"})

    def test_validation_accepts_valid_and_rejects_invalid_values(self):
        doc = self.svc.load()
        valid_vals = dict(doc.values)
        valid_vals.update({
            "AUTO_SUBMIT": "true",
            "MAX_DEEDS": "0",
            "ONLY_VOLUMES": "1, 5, 12",
            "LIST_ORDER": "I,P",
            "ON_VOLUME_FAILURE": "continue",
            "THANA_FUZZY_MIN": "0.75",
        })
        self.assertEqual(self.svc.validate_all(valid_vals), {})

        invalid_vals = dict(doc.values)
        invalid_vals.update({
            "AUTO_SUBMIT": "maybe",
            "MAX_DEEDS": "-5",
            "SEARCH_INDEX_TIMEOUT_MS": "abc",
            "ONLY_VOLUMES": "1,bad,-2",
            "LIST_ORDER": "P,X",
            "ON_VOLUME_FAILURE": "ignore",
            "THANA_FUZZY_MIN": "1.5",
        })
        errors = self.svc.validate_all(invalid_vals)
        for key in (
            "AUTO_SUBMIT",
            "MAX_DEEDS",
            "SEARCH_INDEX_TIMEOUT_MS",
            "ONLY_VOLUMES",
            "LIST_ORDER",
            "ON_VOLUME_FAILURE",
            "THANA_FUZZY_MIN",
        ):
            self.assertIn(key, errors)

        # Failed validation must not modify .env
        before = self.env_path.read_text(encoding="utf-8")
        with self.assertRaises(EnvValidationError):
            self.svc.save_now(doc, invalid_vals)
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), before)
        self.assertEqual(list_backups(self.env_path, self.backups_dir), [])

    def test_system_id_protection_and_timeout(self):
        doc = self.svc.load()
        vals = dict(doc.values)
        vals["SYSTEM_ID"] = "SYS-09"
        before = self.env_path.read_text(encoding="utf-8")

        with self.assertRaises(AuthorizationError):
            self.svc.save_now(doc, vals)
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), before)

        # Unlock with admin code
        self.assertTrue(self.session.unlock(access.Level.ADMIN, "ADMN-1111-2222-3333"))
        self.svc.save_now(doc, vals)
        self.assertEqual(self.svc.load().values["SYSTEM_ID"], "SYS-09")

        # Idle timeout locks SYSTEM_ID again
        doc2 = self.svc.load()
        vals2 = dict(doc2.values)
        vals2["SYSTEM_ID"] = "SYS-10"
        self.now[0] = 301.0
        with self.assertRaises(AuthorizationError):
            self.svc.save_now(doc2, vals2)

    def test_saving_first_system_id_replaces_empty_unquoted_value(self):
        self.env_path.write_bytes(b"SYSTEM_ID=\r\n")
        doc = self.svc.load()
        values = dict(doc.values)
        values["SYSTEM_ID"] = "SYS-09"
        self.assertTrue(self.session.unlock(access.Level.ADMIN, "ADMN-1111-2222-3333"))

        self.svc.save_now(doc, values)

        self.assertEqual(self.svc.load().values["SYSTEM_ID"], "SYS-09")
        self.assertEqual(self.env_path.read_bytes(), b"SYSTEM_ID=SYS-09\r\n")

    def test_backups_retain_latest_10(self):
        for i in range(12):
            doc = self.svc.load()
            vals = dict(doc.values)
            vals["MAX_DEEDS"] = str(10 + i)
            self.svc.save_now(doc, vals)

        backups = list_backups(self.env_path, self.backups_dir)
        self.assertEqual(len(backups), 10)
        self.assertEqual(self.svc.load().values["MAX_DEEDS"], "21")

    def test_failed_backup_does_not_modify_env(self):
        doc = self.svc.load()
        vals = dict(doc.values)
        vals["MAX_DEEDS"] = "999"
        before = self.env_path.read_text(encoding="utf-8")

        with mock.patch("app.core.env_service.create_verified_backup", side_effect=BackupError("disk full")):
            with self.assertRaises(BackupError):
                self.svc.save_now(doc, vals)

        self.assertEqual(self.env_path.read_text(encoding="utf-8"), before)

    def test_external_modification_detection(self):
        doc = self.svc.load()
        # Simulate another editor modifying .env externally
        self.env_path.write_text(SAMPLE_ENV.replace('MAX_DEEDS="50"', 'MAX_DEEDS="88"'), encoding="utf-8")
        vals = dict(doc.values)
        vals["MAX_DEEDS"] = "77"

        with self.assertRaises(ExternalModificationError):
            self.svc.save_now(doc, vals)
        self.assertEqual(self.svc.load().values["MAX_DEEDS"], "88")

    def test_chrome_restart_detection(self):
        old_vals = {"MAX_DEEDS": "50", "DEBUG_PORT": "9222", "CHROME_PROFILE_DIR": "chrome_profile", "CHROME_PATH": ""}
        same = dict(old_vals, MAX_DEEDS="100")
        self.assertFalse(chrome_restart_required(old_vals, same, self.home))
        self.assertTrue(chrome_restart_required(old_vals, dict(old_vals, DEBUG_PORT="9333"), self.home))
        self.assertTrue(chrome_restart_required(old_vals, dict(old_vals, CHROME_PROFILE_DIR="prof2"), self.home))
        self.assertTrue(chrome_restart_required(old_vals, dict(old_vals, CHROME_PATH=r"C:\chrome.exe"), self.home))

    def test_load_repairs_legacy_corrupted_sys_deed_key_with_backup(self):
        self.env_path.write_text(
            'SYSTEM_ID=SYS-01\nLOGIN_BUTTON_SELECTOR=#btn\nCUSTOM_KEEP="ok"\n'
            "SYS-01SYS-01SYS-01SYS-01SYS-01SYS-01DEED_NO=\n",
            encoding="utf-8",
        )
        doc = self.svc.load()
        self.assertNotIn("SYS-01SYS-01SYS-01SYS-01SYS-01SYS-01DEED_NO", doc.values)
        self.assertEqual(doc.values.get("CUSTOM_KEEP"), "ok")
        self.assertEqual(doc.values.get("LOGIN_BUTTON_SELECTOR"), "#btn")
        self.assertNotIn("SYS-01", self.env_path.read_text(encoding="utf-8").splitlines()[-1])
        backups = list_backups(self.env_path, self.backups_dir)
        self.assertTrue(any("env_repair_" in b.name for b in backups))

        # Numeric value in a corrupted key is rescued if DEED_NO is absent
        self.env_path.write_text(
            'SYSTEM_ID=SYS-01\nSYS-01DEED_NO="12345"\n',
            encoding="utf-8",
        )
        doc2 = self.svc.load()
        self.assertNotIn("SYS-01DEED_NO", doc2.values)
        self.assertEqual(doc2.values.get("DEED_NO"), "12345")

    def test_save_repeatedly_when_last_line_lacked_newline_never_concatenates_keys(self):
        self.env_path.write_text("SYSTEM_ID=SYS-01\nLOGIN_BUTTON_SELECTOR=#btn", encoding="utf-8")
        for deed in ("111", "222"):
            doc = self.svc.load()
            vals = dict(doc.values)
            vals["DEED_NO"] = deed
            self.svc.save_now(doc, vals)
        reloaded = self.svc.load()
        self.assertEqual(reloaded.values["SYSTEM_ID"], "SYS-01")
        self.assertEqual(reloaded.values["LOGIN_BUTTON_SELECTOR"], "#btn")
        self.assertEqual(reloaded.values["DEED_NO"], "222")
        self.assertNotIn("SYS-01", "".join(k for k in reloaded.values if k != "SYSTEM_ID"))


class EnvTabWheelGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.env_path = self.home / ".env"
        self.env_path.write_text(SAMPLE_ENV, encoding="utf-8")
        self.svc = EnvService(self.env_path, ROOT / "config" / ".env.example", self.home / "backups")

    def tearDown(self):
        self._tmp.cleanup()

    def test_volume_failure_and_combos_require_focus_for_wheel_events(self):
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QWheelEvent
        from PySide6.QtWidgets import QApplication, QComboBox, QDoubleSpinBox, QSpinBox
        from app.core.access import AccessSession
        from app.ui.env_tab import EnvTab

        app = QApplication.instance() or QApplication([])
        safe_restart = mock.MagicMock()
        safe_restart.controller = mock.MagicMock()
        safe_restart.pending.return_value = None
        tab = EnvTab(self.svc, safe_restart, access.AccessSession(access.LocalBackend()))
        try:
            tab.show()
            app.processEvents()

            combos = tab.card.findChildren(QComboBox)
            self.assertGreater(len(combos), 0)
            for cls in (QComboBox, QSpinBox, QDoubleSpinBox):
                for ctrl in tab.card.findChildren(cls):
                    self.assertEqual(ctrl.focusPolicy(), Qt.FocusPolicy.StrongFocus)

            vol_combo = tab._rows["ON_VOLUME_FAILURE"].widget
            self.assertIsInstance(vol_combo, QComboBox)
            self.assertFalse(vol_combo.hasFocus())
            before_idx = vol_combo.currentIndex()
            before_val = tab._rows["ON_VOLUME_FAILURE"].current_value()

            wheel_ev = QWheelEvent(
                QPointF(10, 10),
                QPointF(10, 10),
                QPointF(0, 0).toPoint(),
                QPointF(0, -120).toPoint(),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(vol_combo, wheel_ev)
            app.processEvents()

            self.assertFalse(wheel_ev.isAccepted())
            self.assertEqual(vol_combo.currentIndex(), before_idx)
            self.assertEqual(tab._rows["ON_VOLUME_FAILURE"].current_value(), before_val)

            # Even a raw QSpinBox guarded inside tab.card must ignore unfocused wheel events
            raw_spin = QSpinBox(tab.card)
            raw_spin.setRange(0, 10)
            raw_spin.setValue(3)
            raw_spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            raw_spin.installEventFilter(tab._wheel_guard)
            spin_wheel = QWheelEvent(
                QPointF(10, 10),
                QPointF(10, 10),
                QPointF(0, 0).toPoint(),
                QPointF(0, 120).toPoint(),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(raw_spin, spin_wheel)
            app.processEvents()
            self.assertEqual(raw_spin.value(), 3)
        finally:
            tab.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
