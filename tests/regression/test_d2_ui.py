import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLineEdit, QMessageBox, QPushButton  # noqa: E402

from app.core import access  # noqa: E402
from app.core.controller import Controller, RunState  # noqa: E402
from app.core.excel_service import ExcelKind  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.core.safe_restart import RestartPhase  # noqa: E402
from app.ui.components import NotificationCenterDialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from tests.unit.test_d2_excel import make_thana_xlsx, make_worklist_xlsx  # noqa: E402
from tests.integration.test_d2_safe_restart import FakeController, SpyChromeManager, wait_for  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


class D2UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / ".env").write_text(
            "PORTAL_USERNAME='u1'\n"
            "PORTAL_PASSWORD='secret'\n"
            'AUTO_SUBMIT="true"\n'
            'MAX_DEEDS="50"\n'
            'LIST_ORDER="P,I"\n'
            'ONLY_VOLUMES="1,2"\n'
            "ON_VOLUME_FAILURE=stop\n"
            "SYSTEM_ID=SYS-01\n",
            encoding="utf-8",
        )
        make_worklist_xlsx(self.home / "worklist.xlsx", [[1, "Purnea", 1980, 1, 1, 2, "NEW"]])
        make_thana_xlsx(self.home / "THANA_NO.xlsx", [["Purnea", "Kasba", "24", "Kasba"]])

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
        self.ctl = Controller(Paths(self.home))
        self.win = MainWindow(ctl=self.ctl, access_session=self.session, workspace_root=self.home)

    def tearDown(self):
        self.win.timer.stop()
        self.win.files_tab.shutdown()
        self.win.safe_restart.shutdown()
        self.win.close()
        self.app.processEvents()
        self._tmp.cleanup()

    def test_tabs_and_typed_controls(self):
        nav_keys = [
            "overview", "automation", "deeds", "downloads", "terminal", "logs",
            "files", "explorer", "env", "updates", "security", "settings",
        ]
        self.assertEqual(list(self.win.pages), nav_keys)
        self.win.sidebar.buttons["automation"].click()
        self.assertIs(self.win.page_stack.currentWidget(), self.win.automation_page)
        self.win.sidebar.buttons["overview"].click()
        self.assertIs(self.win.page_stack.currentWidget(), self.win.dashboard)

        rows = self.win.env_tab._rows
        self.assertIsInstance(rows["AUTO_SUBMIT"].widget, QCheckBox)
        self.assertIsInstance(rows["MAX_DEEDS"].widget, QLineEdit)
        self.assertIsInstance(rows["ON_VOLUME_FAILURE"].widget, QComboBox)
        self.assertIsInstance(rows["ONLY_VOLUMES"].widget, QLineEdit)

    def test_settings_are_saved_as_user_preferences_and_applied(self):
        from app.ui.theme.theme_manager import ThemeManager

        settings = self.win.settings_page
        self.assertEqual(self.win.preferences.ui_theme, "default")
        self.assertEqual(settings.theme_combo.currentData(), "default")

        # Classic default uses exact #F5F7FA / #FFFFFF without frosted glass gradient
        default_qss = ThemeManager("#2563EB", "default").build_qss()
        self.assertIn("background-color: #F5F7FA;", default_qss)
        self.assertIn("background-color: #FFFFFF;", default_qss)
        self.assertNotIn("{{BG_APP}}", default_qss)

        self.win.navigate_page("settings")
        settings.theme_combo.setCurrentIndex(settings.theme_combo.findData("modern_glass"))
        settings.accent_combo.setCurrentIndex(settings.accent_combo.findData("#4F46E5"))
        settings.sidebar_collapsed.setChecked(True)
        settings.page_size.setCurrentIndex(settings.page_size.findData(100))
        settings.terminal_font.setValue(12)
        settings.save()

        saved = self.win.preferences_service.load()
        self.assertEqual(saved.ui_theme, "modern_glass")
        self.assertEqual(saved.accent_color, "#4F46E5")
        self.assertTrue(saved.sidebar_collapsed)
        self.assertEqual(saved.default_page_size, 100)
        self.assertEqual(saved.terminal_font_size, 12)
        self.assertEqual(saved.last_page, "settings")
        self.assertTrue(self.win.sidebar.is_collapsed)
        self.assertEqual(self.win.deeds_tab._page_size, 100)
        self.assertEqual(self.win.theme_manager.ui_theme, "modern_glass")
        modern_qss = self.win.theme_manager.build_qss()
        self.assertIn("qlineargradient", modern_qss)
        self.assertIn("rgba(255, 255, 255, 226)", modern_qss)
        self.assertNotIn("{{BG_APP}}", modern_qss)
        self.assertNotIn("{{CARD_RADIUS}}", modern_qss)
        self.assertNotIn("accent_color", (self.home / ".env").read_text(encoding="utf-8"))

    def test_security_page_master_unlock_and_manual_lock(self):
        page = self.win.security_page
        with mock.patch(
            "app.ui.pages.security_page.QInputDialog.getText",
            return_value=("MAST-AAAA-BBBB-CCCC", True),
        ):
            page.btn_master.click()
        self.assertTrue(self.session.has(access.Level.MASTER))
        self.assertTrue(self.session.has(access.Level.ADMIN))
        self.assertTrue(self.session.has(access.Level.SYSTEM))
        self.assertIn("all Downloads folders", page.fields["levels"].text())

        page.btn_lock.click()
        self.assertFalse(self.session.session_info()["active"])
        self.assertTrue(page.status_badge.text().endswith("Locked"))

    def test_explorer_master_key_browses_all_application_folders(self):
        downloads = self.home / "downloads"
        nested = downloads / "nested"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "visible.txt").write_text("workspace file", encoding="utf-8")
        page = self.win.explorer_page
        self.assertFalse(page.empty_state.isHidden())

        with mock.patch(
            "app.ui.pages.explorer_page.QInputDialog.getText",
            return_value=("MAST-AAAA-BBBB-CCCC", True),
        ):
            page.btn_master.click()

        self.assertTrue(self.session.has(access.Level.MASTER))
        root_names = {
            page.table.item(row, 0).text()
            for row in range(page.table.rowCount())
        }
        self.assertIn(".env", root_names)
        self.assertIn("downloads", root_names)

        page._current_rel = "downloads"
        page.refresh()
        self.assertIn(
            "nested",
            {page.table.item(row, 0).text() for row in range(page.table.rowCount())},
        )
        self.session.lock()
        page.sync_access_state()
        self.assertEqual(page.table.rowCount(), 0)
        self.assertFalse(page.empty_state.isHidden())

    def test_environment_settings_are_grouped_searchable_and_preserve_hidden_edits(self):
        env = self.win.env_tab
        self.assertEqual(env.subtitle.text(), "Editing environment settings")
        self.assertNotIn(str(self.win.env_service.load().path), env.subtitle.text())
        self.assertEqual(env._rows["PORTAL_USERNAME"].group_name, "Portal Credentials")
        self.assertEqual(env._rows["MAX_DEEDS"].group_name, "Processing Limits")
        self.assertEqual(env._rows["GEMINI_API_KEY"].group_name, "AI / Gemini")

        env._rows["MAX_DEEDS"].widget.setText("88")
        env.search_input.setText("portal login username")
        self.assertFalse(env._rows["PORTAL_USERNAME"].row_widgets[0].isHidden())
        self.assertTrue(env._rows["MAX_DEEDS"].row_widgets[0].isHidden())
        self.assertFalse(env._group_headers["Portal Credentials"].isHidden())
        self.assertTrue(env._group_headers["Processing Limits"].isHidden())

        with mock.patch("app.ui.env_tab.EnvPreviewDialog.exec", return_value=QDialog.DialogCode.Accepted):
            env.btn_save.click()
        self.assertEqual(self.win.env_service.load().values["MAX_DEEDS"], "88")

    def test_notification_toast_has_visible_dismiss_button(self):
        self.win.toast_manager.show_toast(
            "File Replaced", "Updated successfully.", "success", duration_ms=0
        )
        card = self.win.toast_manager._cards[-1]
        dismiss = card.findChild(QPushButton, "toast_close")

        self.assertIsNotNone(dismiss)
        self.assertEqual(dismiss.text(), "×")
        self.assertEqual(dismiss.toolTip(), "Dismiss notification")
        self.assertGreaterEqual(dismiss.width(), 26)

        dismiss.click()
        self.assertNotIn(card, self.win.toast_manager._cards)

    def test_notification_center_marks_cards_read_and_updates_unread_count(self):
        self.win.toast_manager.show_toast(
            "File Replaced", "Updated successfully.", "success", duration_ms=0
        )
        manager = self.win.toast_manager
        self.assertEqual(manager.unread_count, 1)
        center = NotificationCenterDialog(manager.history, manager.mark_as_read, self.win)
        mark_read = center.findChild(QPushButton, "mark_read_button")

        self.assertIsNotNone(mark_read)
        self.assertTrue(mark_read.isEnabled())
        mark_read.click()

        self.assertEqual(manager.unread_count, 0)
        self.assertEqual(self.win.topbar.notif_btn.text(), "0")
        self.assertFalse(mark_read.isEnabled())
        center.close()

    def test_secret_masking_and_reveal(self):
        pw_row = self.win.env_tab._rows["PORTAL_PASSWORD"]
        self.assertEqual(pw_row.widget.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNotNone(pw_row.toggle_btn)

        pw_row.toggle_btn.click()
        self.assertEqual(pw_row.widget.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertEqual(pw_row.toggle_btn.text(), "Hide")

        pw_row.toggle_btn.click()
        self.assertEqual(pw_row.widget.echoMode(), QLineEdit.EchoMode.Password)
        self.assertEqual(pw_row.toggle_btn.text(), "Show")

    def test_inline_validation_error_beside_invalid_field(self):
        vol_row = self.win.env_tab._rows["ONLY_VOLUMES"]
        vol_row.widget.setText("1,abc")
        self.assertIn("digits only", vol_row.error_label.text().lower())

        vol_row.widget.setText("1,2,3")
        self.assertEqual(vol_row.error_label.text(), "")

    def test_system_id_unlock_lock_and_idle_timeout(self):
        sys_row = self.win.env_tab._rows["SYSTEM_ID"]
        self.assertTrue(sys_row.widget.isReadOnly())
        self.assertEqual(sys_row.lock_badge.text(), "Locked")

        with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("ADMN-1111-2222-3333", True)):
            sys_row.lock_btn.click()
        self.assertFalse(sys_row.widget.isReadOnly())
        self.assertEqual(sys_row.lock_badge.text(), "Unlocked")

        # 5-minute inactivity timeout re-locks SYSTEM_ID
        self.now[0] = 301.0
        self.win.env_tab.sync_access_state()
        self.assertTrue(sys_row.widget.isReadOnly())
        self.assertEqual(sys_row.lock_badge.text(), "Locked")

        # Manual Lock action
        with mock.patch("app.ui.env_tab.QInputDialog.getText", return_value=("MAST-AAAA-BBBB-CCCC", True)):
            sys_row.lock_btn.click()
        self.assertFalse(sys_row.widget.isReadOnly())
        sys_row.lock_btn.click()
        self.assertTrue(sys_row.widget.isReadOnly())

    def test_confirm_save_first_system_id_persists_and_allows_start(self):
        env_path = self.win.env_service.env_path
        env_path.write_text(
            env_path.read_text(encoding="utf-8").replace("SYSTEM_ID=SYS-01\n", "SYSTEM_ID=\n"),
            encoding="utf-8",
        )
        self.win.env_tab.reload()
        self.assertEqual(self.ctl.paths.system_id, "")

        self.assertTrue(self.session.unlock(access.Level.ADMIN, "ADMN-1111-2222-3333"))
        self.win.env_tab.sync_access_state()
        self.win.env_tab._rows["SYSTEM_ID"].widget.setText("SYS-01")

        from app.ui.env_tab import EnvPreviewDialog
        dialog_exec = EnvPreviewDialog.exec

        def confirm_in_dialog(dialog):
            button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
            QTimer.singleShot(0, button.click)
            return dialog_exec(dialog)

        with mock.patch("app.ui.env_tab.EnvPreviewDialog.exec", new=confirm_in_dialog):
            self.win.env_tab.btn_save.click()

        self.assertEqual(self.win.env_service.load().values["SYSTEM_ID"], "SYS-01")
        self.assertEqual(self.ctl.paths.system_id, "SYS-01")

        with mock.patch.object(self.ctl, "start_batch") as start_batch, mock.patch.object(
            QMessageBox, "question", side_effect=AssertionError("Start should not warn that SYSTEM_ID is unset")
        ):
            self.win.dashboard._start()
        start_batch.assert_called_once_with(target_deeds=None)

    def test_files_tab_displays_metadata_and_rejects_bad_extension(self):
        wl_card = self.win.files_tab.cards[next(iter(self.win.files_tab.cards))]
        self.assertEqual(wl_card.fields["filename"].text(), "worklist.xlsx")
        self.assertEqual(wl_card.fields["rows"].text(), "1")

        bad = self.home / "not_excel.txt"
        bad.write_text("hi", encoding="utf-8")
        with mock.patch.object(QMessageBox, "warning") as warn:
            self.win.files_tab.upload_file("worklist", bad)
            warn.assert_called_once()
        self.assertFalse(wl_card.error_lbl.isHidden())
        self.assertIn(".xlsx", wl_card.error_lbl.text())

    def test_env_save_dialog_and_files_async_upload(self):
        # Env save workflow while stopped
        self.win.env_tab._rows["MAX_DEEDS"].widget.setText("88")
        with mock.patch("app.ui.env_tab.EnvPreviewDialog.exec", return_value=QDialog.DialogCode.Accepted):
            self.win.env_tab.btn_save.click()
        self.assertEqual(self.win.env_service.load().values["MAX_DEEDS"], "88")

        # Files async upload workflow (valid worklist)
        new_wl = make_worklist_xlsx(
            self.home / "upload_wl.xlsx",
            [[1, "Purnea", 1980, 1, 1, 2, "NEW"], [2, "Purnea", 1981, 2, 1, 3, "NEW"]],
        )
        with mock.patch("app.ui.files_tab.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self.win.files_tab.upload_file(ExcelKind.WORKLIST, new_wl)
            self.assertTrue(
                wait_for(lambda: (
                    self.app.processEvents() or True
                ) and self.win.files_tab.cards[ExcelKind.WORKLIST].fields["rows"].text() == "2")
            )
        self.assertEqual(self.win.excel_service.inspect_current(ExcelKind.WORKLIST).row_count, 2)

    def test_on_volume_failure_default_option_and_reset_button(self):
        row = self.win.env_tab._rows["ON_VOLUME_FAILURE"]
        combo = row.widget
        items = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
        self.assertEqual(items, [("Default (stop)", ""), ("stop", "stop"), ("continue", "continue")])

        # Choose Default (stop) -> removes ON_VOLUME_FAILURE so code default 'stop' applies
        combo.setCurrentIndex(0)
        with mock.patch("app.ui.env_tab.EnvPreviewDialog.exec", return_value=QDialog.DialogCode.Accepted):
            self.win.env_tab.btn_save.click()
        self.assertNotIn("ON_VOLUME_FAILURE", self.win.env_service.load().values)

        # Choose 'continue' and save, then reset via Default button
        row = self.win.env_tab._rows["ON_VOLUME_FAILURE"]
        row.widget.setCurrentIndex(2)
        with mock.patch("app.ui.env_tab.EnvPreviewDialog.exec", return_value=QDialog.DialogCode.Accepted):
            self.win.env_tab.btn_save.click()
        self.assertEqual(self.win.env_service.load().values["ON_VOLUME_FAILURE"], "continue")

        row = self.win.env_tab._rows["ON_VOLUME_FAILURE"]
        row.default_btn.click()
        self.assertEqual(row.current_value(), "")

        # Show all code defaults toggle reveals additional code settings
        self.assertNotIn("TIMEOUT_MS", self.win.env_tab._rows)
        self.win.env_tab.chk_show_all.setChecked(True)
        self.assertIn("TIMEOUT_MS", self.win.env_tab._rows)

    def test_restart_banner_timeout_force_stop_and_rollback(self):
        fake_ctl = FakeController(Paths(self.home))
        from app.core.safe_restart import SafeRestartService
        sr = SafeRestartService(
            fake_ctl,
            self.win.env_service,
            self.win.excel_service,
            chrome_manager=SpyChromeManager(),
            logger=self.win.logger,
            graceful_timeout_s=5.0,
            startup_monitor_s=60.0,
            clock=lambda: self.now[0],
            auto_thread=False,
        )
        win2 = MainWindow(
            ctl=fake_ctl,
            access_session=self.session,
            safe_restart=sr,
            workspace_root=self.home,
        )
        try:
            fake_ctl.start()
            doc = win2.env_service.load()
            sr.apply_env_change(doc, dict(doc.values, MAX_DEEDS="123"))
            win2.refresh()
            self.assertFalse(win2.restart_banner.isHidden())
            self.assertIn("Restart Pending", win2.restart_banner.message_lbl.text())

            # Timeout -> banner offers Continue Waiting & Force Stop
            self.now[0] = 6.0
            sr.tick()
            win2.refresh()
            self.assertEqual(sr.status().phase, RestartPhase.TIMED_OUT)
            self.assertFalse(win2.restart_banner.btn_force_stop.isHidden())

            # Force stop requires explicit confirmation
            with mock.patch("app.ui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
                win2.restart_banner.btn_force_stop.click()
            self.assertEqual(fake_ctl.force_calls, 0)

            with mock.patch("app.ui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                win2.restart_banner.btn_force_stop.click()
            self.assertEqual(fake_ctl.force_calls, 1)
            self.assertEqual(win2.env_service.load().values["MAX_DEEDS"], "123")

            # Startup failure -> rollback confirmation restores original value
            self.now[0] = 15.0
            fake_ctl.state = RunState.STOPPED
            fake_ctl.last_exit_code = 1
            sr.tick()
            win2.refresh()
            self.assertEqual(sr.status().phase, RestartPhase.STARTUP_FAILED)

            with mock.patch("app.ui.main_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), \
                 mock.patch("app.ui.main_window.QMessageBox.information"):
                win2.restart_banner.btn_rollback.click()
            self.assertEqual(win2.env_service.load().values["MAX_DEEDS"], "50")
        finally:
            win2.timer.stop()
            win2.files_tab.shutdown()
            sr.shutdown()
            win2.close()
            self.app.processEvents()

    def test_files_upload_runs_confirmation_on_gui_thread_without_mock(self):
        new_thana = make_thana_xlsx(
            self.home / "new_thana_real_dialog.xlsx",
            [["Purnea", "Kasba", "24", "Kasba"], ["Purnea", "Dhamdaha", "31", "Dhamdaha"]],
        )
        observed = {"threads": [], "modal_seen": False}
        orig_handler = self.win.files_tab._handle_validation_result

        def _spy_handler(res):
            observed["threads"].append(threading.current_thread() is threading.main_thread())
            return orig_handler(res)

        def _click_yes():
            modal = self.app.activeModalWidget()
            if isinstance(modal, QMessageBox):
                for btn in modal.findChildren(QPushButton):
                    if "Yes" in btn.text():
                        observed["modal_seen"] = True
                        btn.click()
                        return
            QTimer.singleShot(25, _click_yes)

        self.win.navigate_page("files")
        self.win.show()
        with mock.patch.object(self.win.files_tab, "_handle_validation_result", side_effect=_spy_handler):
            QTimer.singleShot(25, _click_yes)
            self.win.files_tab.upload_file(ExcelKind.THANA, new_thana)
            self.assertTrue(
                wait_for(
                    lambda: (self.app.processEvents(), not self.win.files_tab._op_busy and observed["modal_seen"])[1],
                    timeout=5.0,
                ),
                "Real confirmation dialog did not appear on main thread",
            )
            self.app.processEvents()

        self.assertEqual(observed["threads"], [True])
        self.assertIn("Replaced THANA_NO.xlsx", self.win.files_tab.cards[ExcelKind.THANA].error_lbl.text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
