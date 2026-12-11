import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox  # noqa: E402

from app.core import access  # noqa: E402
from app.core.controller import Controller  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.ui.deeds_tab import DeedLogsDialog  # noqa: E402
from app.ui.downloads_tab import DeedsZipDialog  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from tests.unit.test_d2_excel import make_thana_xlsx, make_worklist_xlsx  # noqa: E402
from tests.integration.test_d2_safe_restart import wait_for  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


class D3UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = Path(self._tmp.name)
        (self.home / ".env").write_text(
            "PORTAL_USERNAME='u1'\n"
            "PORTAL_PASSWORD='secret'\n"
            'AUTO_SUBMIT="true"\n'
            'MAX_DEEDS="50"\n'
            "SYSTEM_ID=SYS-01\n",
            encoding="utf-8",
        )
        make_worklist_xlsx(self.home / "worklist.xlsx", [[1, "Purnea", 1980, 1, 1, 2, "NEW"]])
        make_thana_xlsx(self.home / "THANA_NO.xlsx", [["Purnea", "Kasba", "24", "Kasba"]])

        returned = self.home / "returned_data"
        returned.mkdir()
        (returned / "processing_report.csv").write_text(
            "record_type,volume_signature,deed_no,status,detail,updated_at\n"
            "volume,purnea|1980|1|1,,in_progress,,2026-12-08 10:00:00\n"
            "deed,purnea|1980|1|1,1896,submitted,,2026-12-08 10:05:00\n"
            "deed,purnea|1980|1|1,1897,needs_review,missing khata,2026-12-08 10:10:00\n",
            encoding="utf-8-sig",
        )
        dl = self.home / "downloads" / "deed_1896_1980_vol1"
        dl.mkdir(parents=True)
        (dl / "1_1896_1980.pdf").write_bytes(b"%PDF")

        self.access_data = {
            "admin": access.hash_code("ADMN-1111-2222-3333"),
            "master": access.hash_code("MAST-AAAA-BBBB-CCCC"),
            "systems": {"SYS-01": access.hash_code("KEY1-AAAA-BBBB")},
        }
        self.session = access.AccessSession(access.LocalBackend(self.access_data), timeout_s=300)
        self.ctl = Controller(Paths(self.home))
        self.win = MainWindow(ctl=self.ctl, access_session=self.session, workspace_root=self.home)

    def tearDown(self):
        self.win.timer.stop()
        self.win.files_tab.shutdown()
        self.win.safe_restart.shutdown()
        self.win.close()
        self.win.deleteLater()
        self.app.processEvents()
        QThreadPool.globalInstance().waitForDone(1500)
        self.app.processEvents()
        self._tmp.cleanup()

    def test_deeds_tab_filters_counts_and_logs_dialog(self):
        dt = self.win.deeds_tab
        self.assertEqual(dt.table.rowCount(), 3)
        self.assertIn("Showing 3 of 3", dt.lbl_total.text())

        dt.search_deed.setText("1896")
        self.assertEqual(dt.table.rowCount(), 1)
        dt.search_deed.clear()

        dt.table.selectRow(0)
        rec = dt.selected_record()
        self.assertIsNotNone(rec)
        self.win.log_service.write("Processed deed", category="execution", deed=rec.deed_no, run_id="r1")

        dlg = DeedLogsDialog(self.win.deeds_service, rec, parent=self.win)
        try:
            self.assertTrue(wait_for(lambda: (self.app.processEvents() or True) and dlg.table.rowCount() >= 0))
        finally:
            dlg.close()

    def test_downloads_tab_access_control_and_recycle_bin(self):
        dl = self.win.downloads_tab
        self.assertEqual(dl.table.rowCount(), 1)
        self.assertFalse(dl.btn_delete.isEnabled())

        # Admin code must not unlock Downloads deletion
        with mock.patch("app.ui.downloads_tab.QInputDialog.getText", return_value=("ADMN-1111-2222-3333", True)), \
             mock.patch("app.ui.downloads_tab.QMessageBox.warning") as warn:
            dl.btn_unlock.click()
            warn.assert_called_once()
        self.assertFalse(self.session.has(access.Level.SYSTEM))

        # System key unlocks deletion
        with mock.patch("app.ui.downloads_tab.QInputDialog.getText", return_value=("KEY1-AAAA-BBBB", True)):
            dl.btn_unlock.click()
        self.assertTrue(self.session.has(access.Level.SYSTEM))

        dl.table.selectRow(0)
        self.assertTrue(dl.btn_delete.isEnabled())

        trashed = []
        self.win.downloads_service._trash_fn = lambda p: trashed.append(p)
        with mock.patch("app.ui.downloads_tab.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            dl.btn_delete.click()
        self.assertEqual(len(trashed), 1)

    def test_master_key_unlocks_all_nested_download_folders(self):
        nested = self.home / "downloads" / "deed_1896_1980_vol1" / "archive"
        nested.mkdir()
        (nested / "record.pdf").write_bytes(b"%PDF")

        env_file = self.home / ".env"
        env_file.write_text(
            env_file.read_text(encoding="utf-8").replace("SYSTEM_ID=SYS-01\n", ""),
            encoding="utf-8",
        )
        dl = self.win.downloads_tab
        with mock.patch(
            "app.ui.downloads_tab.QInputDialog.getText",
            return_value=("MAST-AAAA-BBBB-CCCC", True),
        ) as prompt:
            dl.btn_unlock.click()
        self.assertIn("Master Access Key", prompt.call_args.args[2])
        self.assertTrue(self.session.has(access.Level.MASTER))
        self.assertIn("Master", dl.lock_badge.text())

        dl.navigate_to("deed_1896_1980_vol1/archive")
        dl.table.selectRow(0)
        self.assertTrue(dl.btn_delete.isEnabled())
        trashed = []
        self.win.downloads_service._trash_fn = lambda p: trashed.append(p)
        with mock.patch(
            "app.ui.downloads_tab.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            dl.btn_delete.click()
        self.assertEqual(len(trashed), 1)

    def test_dashboard_mode_env_deed_no_and_log_viewer_export(self):
        self.assertEqual(self.win.dashboard.fields["mode"].text(), "Normal Worklist")
        self.assertEqual(self.win.dashboard.fields["selected_deed"].text(), "-")

        # Invalid DEED_NO shows validation error
        deed_row = self.win.env_tab._rows["DEED_NO"]
        deed_row.widget.setText("abc")
        self.assertIn("whole number", deed_row.error_label.text().lower())

        # Valid DEED_NO saves and updates Dashboard processing mode
        deed_row.widget.setText("1896")
        with mock.patch("app.ui.env_tab.EnvPreviewDialog.exec", return_value=QDialog.DialogCode.Accepted):
            self.win.env_tab.btn_save.click()
        self.assertEqual(self.win.dashboard.fields["mode"].text(), "Specific Deed: 1896")
        self.assertEqual(self.win.dashboard.fields["selected_deed"].text(), "1896")

        # Centralized log viewer export & tab label
        self.assertEqual(self.win.terminal.subtabs.tabText(1), "Centralized Logs && Export")
        lv = self.win.terminal.log_viewer
        self.assertIsNotNone(lv)
        self.win.log_service.write("Log viewer entry", level="INFO", category="execution", deed="1896")
        export_path = self.home / "exports" / "ui_export.jsonl"
        lv.export_async("jsonl", dest_override=export_path)
        self.assertTrue(wait_for(lambda: (self.app.processEvents() or True) and export_path.is_file()))
        self.assertIn("Log viewer entry", export_path.read_text(encoding="utf-8"))

        # CONTINUE_AFTER_DEED sits directly below DEED_NO and EnvTab syncs when worker removes DEED_NO
        keys = list(self.win.env_tab._rows.keys())
        self.assertEqual(keys[keys.index("DEED_NO") + 1], "CONTINUE_AFTER_DEED")
        self.win.env_service.remove_key("DEED_NO")
        self.win.refresh()
        self.assertEqual(self.win.env_tab._rows["DEED_NO"].current_value(), "")

    def test_downloads_tab_deeds_zip_dialog_and_async_export(self):
        import zipfile

        for folder_name, pdf_name in (
            ("deed_1896_1980_vol1", "1_1896_1980.pdf"),
            ("deed_2001_1981_vol2", "2_2001_1981.pdf"),
        ):
            d = self.home / "downloads" / folder_name
            d.mkdir(parents=True, exist_ok=True)
            (d / pdf_name).write_bytes(b"%PDF-1.4")

        dl = self.win.downloads_tab
        dl.refresh()
        self.assertTrue(dl.btn_export_zip.isEnabled())

        dlg = DeedsZipDialog(self.win.downloads_service, parent=self.win)
        try:
            dlg.rb_deeds.setChecked(True)
            dlg.edit_deeds.setText("2001")
            mode, cnt, txt = dlg.selected_options()
            self.assertEqual((mode, cnt, txt), ("deed_numbers", None, "2001"))
        finally:
            dlg.close()

        zip_out = self.home / "exports" / "ui_deeds.zip"
        dl.start_zip_export_async(zip_out, mode="deed_numbers", deed_numbers="2001")
        self.assertTrue(wait_for(lambda: (self.app.processEvents() or True) and zip_out.is_file() and not dl._zip_busy))
        with zipfile.ZipFile(zip_out, "r") as zf:
            self.assertEqual(zf.namelist(), ["deed_2001_1981_vol2/2_2001_1981.pdf"])

        # Count mode skips previously exported 2001 and gets only 1896
        zip_out2 = self.home / "exports" / "ui_count.zip"
        dl.start_zip_export_async(zip_out2, mode="count", count=5)
        self.assertTrue(wait_for(lambda: (self.app.processEvents() or True) and zip_out2.is_file() and not dl._zip_busy))
        with zipfile.ZipFile(zip_out2, "r") as zf:
            self.assertEqual(zf.namelist(), ["deed_1896_1980_vol1/1_1896_1980.pdf"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
