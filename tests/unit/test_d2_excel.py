import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.applog import AppLogger  # noqa: E402
from app.core.excel_service import ExcelKind, ExcelService, ExcelValidationError  # noqa: E402
from app.core.files import BackupError, list_backups  # noqa: E402


def make_worklist_xlsx(path: Path, rows: list[list], headers: list | None = None) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.append(
        headers
        if headers is not None
        else ["S. No.", "Registration Office", "Volume Year", "Volume No.", "Book No.", "Deed Count", "Request Type"]
    )
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()
    return path


def make_thana_xlsx(path: Path, rows: list[list], headers: list | None = None) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.append(
        headers
        if headers is not None
        else ["SRO Name", "Circle Name", "Thana No", "Village Name"]
    )
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()
    return path


class ExcelServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.backups_dir = self.home / "backups"
        self.logger = AppLogger(self.home / "logs" / "app.log")
        self.svc = ExcelService(self.home, backups_dir=self.backups_dir, logger=self.logger)

        self.valid_worklist = make_worklist_xlsx(
            self.home / "src_worklist.xlsx",
            [[1, "Purnea Sadar", 1980, 12, 1, 5, "NEW"], [2, "Purnea Sadar", 1981, 13, 1, 3, "NEW"]],
        )
        self.valid_thana = make_thana_xlsx(
            self.home / "src_thana.xlsx",
            [["Purnea Sadar", "Krityanand Nagar", "341", "Banaili"], ["Purnea Sadar", "Kasba", "24", "Kasba"]],
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_target_filenames(self):
        self.assertEqual(self.svc.target_path(ExcelKind.WORKLIST), self.home / "worklist.xlsx")
        self.assertEqual(self.svc.target_path(ExcelKind.THANA), self.home / "THANA_NO.xlsx")

    def test_valid_worklist_and_thana_validation(self):
        res_w = self.svc.validate_file(ExcelKind.WORKLIST, self.valid_worklist)
        self.assertTrue(res_w.valid)
        self.assertEqual(res_w.row_count, 2)
        self.assertEqual(res_w.target_filename, "worklist.xlsx")

        res_t = self.svc.validate_file(ExcelKind.THANA, self.valid_thana)
        self.assertTrue(res_t.valid)
        self.assertEqual(res_t.row_count, 2)
        self.assertEqual(res_t.target_filename, "THANA_NO.xlsx")

    def test_rejects_unsupported_and_invalid_worklist(self):
        txt = self.home / "bad.csv"
        txt.write_text("a,b,c\n", encoding="utf-8")
        res_ext = self.svc.validate_file(ExcelKind.WORKLIST, txt)
        self.assertFalse(res_ext.valid)
        self.assertIn(".xlsx", res_ext.error)

        xlsm = self.home / "bad.xlsm"
        make_worklist_xlsx(xlsm, [[1, "Purnea", 1980, 1, 1, 2, "NEW"]])
        self.assertFalse(self.svc.validate_file(ExcelKind.WORKLIST, xlsm).valid)

        missing_col = make_worklist_xlsx(
            self.home / "missing_col.xlsx",
            [[1, "Purnea", 1980]],
            headers=["S. No.", "Registration Office", "Volume Year"],
        )
        res_col = self.svc.validate_file(ExcelKind.WORKLIST, missing_col)
        self.assertFalse(res_col.valid)
        self.assertIn("Required columns not found", res_col.error)

        missing_cell = make_worklist_xlsx(
            self.home / "missing_cell.xlsx",
            [[1, "Purnea", None, 12, 1, 5, "NEW"]],
        )
        res_cell = self.svc.validate_file(ExcelKind.WORKLIST, missing_cell)
        self.assertFalse(res_cell.valid)
        self.assertIn("Volume Year", res_cell.error)

    def test_rejects_invalid_thana(self):
        missing_col = make_thana_xlsx(
            self.home / "bad_thana_col.xlsx",
            [["Purnea", "Circle", "1"]],
            headers=["SRO Name", "Circle Name", "Thana No"],
        )
        res = self.svc.validate_file(ExcelKind.THANA, missing_col)
        self.assertFalse(res.valid)
        self.assertIn("missing columns", res.error)

        empty_rows = make_thana_xlsx(self.home / "empty_thana.xlsx", [])
        res_empty = self.svc.validate_file(ExcelKind.THANA, empty_rows)
        self.assertFalse(res_empty.valid)

        zero_sheet = self.home / "zero.xlsx"
        wb = Workbook()
        wb.save(zero_sheet)
        wb.close()
        res_zero = self.svc.validate_file(ExcelKind.THANA, zero_sheet)
        self.assertFalse(res_zero.valid)

    def test_replace_backup_and_atomic_replacement(self):
        # Seed original worklist.xlsx (1 row)
        orig = make_worklist_xlsx(
            self.home / "worklist.xlsx",
            [[1, "Old Office", 1975, 1, 1, 1, "NEW"]],
        )
        orig_bytes = orig.read_bytes()

        backup, target, res = self.svc.replace_now(ExcelKind.WORKLIST, self.valid_worklist)
        self.assertEqual(target, self.home / "worklist.xlsx")
        self.assertEqual(res.row_count, 2)
        self.assertIsNotNone(backup)
        self.assertEqual(backup.read_bytes(), orig_bytes)
        self.assertEqual(target.read_bytes(), self.valid_worklist.read_bytes())

        info = self.svc.inspect_current(ExcelKind.WORKLIST)
        self.assertTrue(info.exists)
        self.assertEqual(info.filename, "worklist.xlsx")
        self.assertEqual(info.row_count, 2)
        self.assertGreater(info.size_bytes, 0)

        # Keep only latest 10 backups
        for i in range(11):
            src = make_worklist_xlsx(
                self.home / f"src_{i}.xlsx",
                [[1, "Office", 1980, i + 10, 1, 2, "NEW"]],
            )
            self.svc.replace_now(ExcelKind.WORKLIST, src)
        self.assertEqual(len(list_backups(target, self.backups_dir)), 10)

    def test_original_intact_after_validation_or_backup_or_replace_failure(self):
        orig = make_thana_xlsx(
            self.home / "THANA_NO.xlsx",
            [["Purnea Sadar", "Kasba", "24", "Kasba"]],
        )
        orig_bytes = orig.read_bytes()

        bad_thana = make_thana_xlsx(self.home / "bad.xlsx", [])
        with self.assertRaises(ExcelValidationError):
            self.svc.replace_now(ExcelKind.THANA, bad_thana)
        self.assertEqual(orig.read_bytes(), orig_bytes)

        with mock.patch("app.core.excel_service.create_verified_backup", side_effect=BackupError("io error")):
            with self.assertRaises(BackupError):
                self.svc.replace_now(ExcelKind.THANA, self.valid_thana)
        self.assertEqual(orig.read_bytes(), orig_bytes)

        with mock.patch("app.core.excel_service.atomic_replace_from_file", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                self.svc.replace_now(ExcelKind.THANA, self.valid_thana)
        self.assertEqual(orig.read_bytes(), orig_bytes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
