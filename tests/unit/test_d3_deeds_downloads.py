import os
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.core import access  # noqa: E402
from app.core.applog import AppLogger, LogQuery  # noqa: E402
from app.core.deeds_service import DeedFilter, DeedsService  # noqa: E402
from app.core.downloads_service import (  # noqa: E402
    DownloadsAuthError,
    DownloadsError,
    DownloadsService,
    PathSecurityError,
)


class DeedsServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.returned = self.home / "returned_data"
        self.returned.mkdir()
        self.report = self.returned / "processing_report.csv"
        self.logs_dir = self.home / "logs"
        self.logger = AppLogger(self.logs_dir / "app.log", logs_dir=self.logs_dir, env_path=self.home / ".env")
        self.svc = DeedsService(self.report, returned_dir=self.returned, log_service=self.logger.service)

    def tearDown(self):
        self._tmp.cleanup()

    def test_load_filter_counts_and_preserve_history(self):
        self.report.write_text(
            "record_type,volume_signature,deed_no,status,detail,updated_at\n"
            "volume,purnea|1977|39|1,,in_progress,,2026-12-01 10:00:00\n"
            "deed,purnea|1977|39|1,1895,submitted,,2026-12-01 10:05:00\n"
            "deed,purnea|1977|39|1,1896,needs_review,Khata issue,2026-12-02 11:00:00\n",
            encoding="utf-8-sig",
        )
        snap = self.svc.load()
        self.assertEqual(snap.total_count, 3)
        self.assertEqual(snap.status_counts, {"in_progress": 1, "submitted": 1, "needs_review": 1})

        # Search and filter
        self.assertEqual(self.svc.filter_records(snap.records, DeedFilter(deed_search="1896")).total_count, 1)
        self.assertEqual(self.svc.filter_records(snap.records, DeedFilter(volume_search="39|1")).total_count, 3)
        self.assertEqual(self.svc.filter_records(snap.records, DeedFilter(status="submitted")).total_count, 1)
        self.assertEqual(self.svc.filter_records(snap.records, DeedFilter(record_type="volume")).total_count, 1)
        self.assertEqual(
            self.svc.filter_records(
                snap.records,
                DeedFilter(start_date=date(2026, 12, 2), end_date=date(2026, 12, 2)),
            ).total_count,
            1,
        )

        # Simulate a new run rewriting processing_report.csv with a new deed only
        self.report.write_text(
            "record_type,volume_signature,deed_no,status,detail,updated_at\n"
            "deed,purnea|1978|5|1,2001,submitted,,2026-12-03 09:00:00\n",
            encoding="utf-8-sig",
        )
        snap2 = self.svc.load()
        self.assertEqual(snap2.total_count, 4)

    def test_handles_locked_and_malformed_csv_and_links_logs(self):
        self.report.write_text(
            "record_type,volume_signature,deed_no,status,detail,updated_at\n"
            "deed,purnea|1977|39|1,1896,submitted,,2026-12-02 11:00:00\n"
            ",,,\n"
            "bad_short_row\n",
            encoding="utf-8-sig",
        )
        snap = self.svc.load()
        self.assertEqual(snap.total_count, 1)

        with mock.patch("pathlib.Path.open", side_effect=PermissionError("locked in Excel")):
            locked_snap = self.svc.load()
        self.assertTrue(locked_snap.stale)
        self.assertEqual(locked_snap.total_count, 1)

        # Deed log inspection
        self.logger.service.write("Step 1", category="execution", deed="1896", volume="purnea|1977|39|1", run_id="r1")
        self.logger.service.write("Other deed", category="execution", deed="9999", volume="purnea|1977|39|1", run_id="r1")
        deed_logs = self.svc.logs_for_record(snap.records[0])
        self.assertEqual(len(deed_logs), 1)
        self.assertEqual(deed_logs[0].deed, "1896")


class DownloadsServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.downloads = self.home / "downloads"
        self.downloads.mkdir()
        self.logs_dir = self.home / "logs"
        self.logger = AppLogger(self.logs_dir / "app.log", logs_dir=self.logs_dir, env_path=self.home / ".env")
        self.access_data = {
            "admin": access.hash_code("ADMN-1111-2222-3333"),
            "master": access.hash_code("MAST-AAAA-BBBB-CCCC"),
            "systems": {
                "SYS-01": access.hash_code("KEY1-AAAA-BBBB"),
                "SYS-02": access.hash_code("KEY2-CCCC-DDDD"),
            },
        }
        self.session = access.AccessSession(access.LocalBackend(self.access_data), timeout_s=300)
        self.opened = []
        self.trashed = []
        self.svc = DownloadsService(
            self.downloads,
            logger=self.logger,
            trash_fn=lambda p: self.trashed.append(Path(p)),
            open_fn=lambda p: self.opened.append(Path(p)),
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_browse_open_and_security_boundaries(self):
        sub = self.downloads / "deed_1896_1977_vol58963"
        sub.mkdir()
        pdf = sub / "58963_1896_1977.pdf"
        pdf.write_bytes(b"%PDF-1.4")

        listing = self.svc.list_directory()
        self.assertEqual([e.name for e in listing.entries], ["deed_1896_1977_vol58963"])

        sub_listing = self.svc.list_directory("deed_1896_1977_vol58963")
        self.assertEqual([e.name for e in sub_listing.entries], ["58963_1896_1977.pdf"])

        # Open requires no key
        self.svc.open_item("deed_1896_1977_vol58963/58963_1896_1977.pdf")
        self.assertEqual(self.opened, [pdf.resolve()])

        # Reject path traversal and root deletion
        with self.assertRaises(PathSecurityError):
            self.svc.resolve_safe_path("../.env")
        with self.assertRaises(PathSecurityError):
            self.svc.resolve_safe_path("", allow_root=False)

        # Reject symlink / reparse point escape
        outside = self.home / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        with mock.patch("app.core.downloads_service._is_reparse_or_symlink", side_effect=lambda p: p.name == "escape"):
            (self.downloads / "escape").write_text("x", encoding="utf-8")
            with self.assertRaises(PathSecurityError):
                self.svc.resolve_safe_path("escape")

    def test_access_control_recycle_bin_partial_failure_and_audit(self):
        f1 = self.downloads / "a.pdf"
        f2 = self.downloads / "b.pdf"
        f1.write_bytes(b"111")
        f2.write_bytes(b"22222")

        # Admin code cannot unlock SYSTEM deletion
        self.assertFalse(self.session.unlock(access.Level.SYSTEM, "ADMN-1111-2222-3333", "SYS-01"))
        with self.assertRaises(DownloadsAuthError):
            self.svc.delete_items(["a.pdf"], self.session, "SYS-01")

        # Wrong system key fails
        self.assertFalse(self.session.unlock(access.Level.SYSTEM, "KEY2-CCCC-DDDD", "SYS-01"))

        # Correct system key succeeds
        self.assertTrue(self.session.unlock(access.Level.SYSTEM, "KEY1-AAAA-BBBB", "SYS-01"))

        # Simulate partial failure on b.pdf
        def trash_partial(p):
            if Path(p).name == "b.pdf":
                raise PermissionError("file in use")
            self.trashed.append(Path(p))

        self.svc._trash_fn = trash_partial
        res = self.svc.delete_items(["a.pdf", "b.pdf"], self.session, "SYS-01")
        self.assertEqual([p.name for p in res.deleted], ["a.pdf"])
        self.assertEqual(len(res.failed), 1)
        self.assertEqual(res.failed[0][0].name, "b.pdf")

        # Audit logged without plaintext key
        audit_logs = self.logger.service.query(LogQuery(search="Downloads delete"))
        self.assertGreaterEqual(len(audit_logs), 2)
        for entry in audit_logs:
            self.assertNotIn("KEY1-AAAA-BBBB", entry.message)

    def test_master_key_allows_nested_folder_deletion_without_system_id(self):
        nested = self.downloads / "archive" / "year" / "deeds"
        nested.mkdir(parents=True)
        (nested / "record.pdf").write_bytes(b"record")
        self.assertTrue(
            self.session.unlock(access.Level.SYSTEM, "MAST-AAAA-BBBB-CCCC")
        )
        self.assertTrue(self.session.has(access.Level.MASTER))
        self.assertTrue(self.session.has(access.Level.ADMIN))

        result = self.svc.delete_items(["archive/year/deeds"], self.session, "")

        self.assertEqual(result.deleted, [nested.resolve()])
        self.assertEqual(self.trashed, [nested.resolve()])
        audit_logs = self.logger.service.query(LogQuery(search="Downloads delete"))
        self.assertTrue(any("access_level=MASTER" in entry.message for entry in audit_logs))

    def test_deed_zip_export_all_count_no_repeats_and_comma_deed_numbers(self):
        # Create 3 deed folders with deterministic mtimes
        specs = [
            ("deed_101_1977_vol1", "1_101_1977.pdf", 1000.0),
            ("deed_102_1977_vol1", "1_102_1977.pdf", 2000.0),
            ("deed_103_1978_vol2", "2_103_1978.pdf", 3000.0),
        ]
        for folder_name, pdf_name, mtime in specs:
            folder = self.downloads / folder_name
            folder.mkdir(parents=True)
            pdf = folder / pdf_name
            pdf.write_bytes(pdf_name.encode("utf-8"))
            (folder / "meta.json").write_text('{"doct_no": "' + folder_name.split("_")[1] + '"}', encoding="utf-8")
            os.utime(folder, (mtime, mtime))

        exports_dir = self.home / "exports"
        # 1. Count mode: download 2 -> gets oldest 2 unexported (101, 102)
        res1 = self.svc.export_deeds_zip(exports_dir / "batch1.zip", mode="count", count=2)
        self.assertEqual(res1.exported_folders, ["deed_101_1977_vol1", "deed_102_1977_vol1"])
        with zipfile.ZipFile(res1.zip_path, "r") as zf:
            self.assertIn("deed_101_1977_vol1/1_101_1977.pdf", zf.namelist())
            self.assertIn("deed_102_1977_vol1/1_102_1977.pdf", zf.namelist())

        # 2. Count mode again: previously downloaded (101, 102) must NOT come again -> gets only 103
        res2 = self.svc.export_deeds_zip(exports_dir / "batch2.zip", mode="count", count=2)
        self.assertEqual(res2.exported_folders, ["deed_103_1978_vol2"])
        self.assertEqual(res2.skipped_exported, ["deed_101_1977_vol1", "deed_102_1977_vol1"])

        # 3. Count mode when all deeds were already downloaded -> error without empty zip
        with self.assertRaises(DownloadsError):
            self.svc.export_deeds_zip(exports_dir / "batch3.zip", mode="count", count=1)
        self.assertFalse((exports_dir / "batch3.zip").exists())

        # 4. Specific comma-separated deed numbers CAN re-download previously downloaded deeds
        res_deeds = self.svc.export_deeds_zip(
            exports_dir / "specific.zip",
            mode="deed_numbers",
            deed_numbers="103, 0101, 9999",
        )
        self.assertEqual(res_deeds.exported_folders, ["deed_103_1978_vol2", "deed_101_1977_vol1"])
        self.assertEqual(res_deeds.missing_deeds, ["9999"])
        with zipfile.ZipFile(res_deeds.zip_path, "r") as zf:
            self.assertIn("deed_101_1977_vol1/1_101_1977.pdf", zf.namelist())
            self.assertIn("deed_103_1978_vol2/2_103_1978.pdf", zf.namelist())

        # 5. All mode CAN re-download all deed folders even after history recorded them
        res_all = self.svc.export_deeds_zip(exports_dir / "all_deeds.zip", mode="all")
        self.assertEqual(
            res_all.exported_folders,
            ["deed_101_1977_vol1", "deed_102_1977_vol1", "deed_103_1978_vol2"],
        )

        # 6. Clearing history lets Count mode pick from all folders again
        self.assertEqual(self.svc.clear_zip_history(), 3)
        res_reset = self.svc.export_deeds_zip(exports_dir / "after_reset.zip", mode="count", count=1)
        self.assertEqual(res_reset.exported_folders, ["deed_101_1977_vol1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
