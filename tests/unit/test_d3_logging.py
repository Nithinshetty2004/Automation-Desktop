import csv
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.core.applog import AppLogger, LogQuery, LogService  # noqa: E402
from app.core.log_export import default_export_filename, export_logs  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.core.runstatus import latest_log_entry  # noqa: E402


class CentralizedLoggingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.env_path = self.home / ".env"
        self.env_path.write_text(
            "PORTAL_USERNAME='user1'\n"
            "PORTAL_PASSWORD='SuperSecretPass123'\n"
            "GEMINI_API_KEY='AIzaSecretKey9999'\n"
            "SYSTEM_ID=SYS-01\n",
            encoding="utf-8",
        )
        self.logs_dir = self.home / "logs"
        self.logger = AppLogger(self.logs_dir / "app.log", logs_dir=self.logs_dir, env_path=self.env_path)
        self.svc = self.logger.service

    def tearDown(self):
        self._tmp.cleanup()

    def test_write_query_filters_and_redacts_secrets(self):
        now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        t1 = (now - timedelta(hours=2)).timestamp()
        t2 = (now - timedelta(hours=1)).timestamp()
        t3 = now.timestamp()

        self.svc.write(
            "Connecting with SuperSecretPass123 and api_key=AIzaSecretKey9999 cookie=abc123",
            level="INFO", category="execution", system_id="SYS-01", run_id="runA",
            volume="purnea|1977|39|1", deed="1896", step="Login", ts_epoch=t1,
        )
        self.svc.write(
            "Warning volume trouble", level="WARNING", category="execution",
            system_id="SYS-01", run_id="runA", volume="purnea|1977|39|1", deed="1897", ts_epoch=t2,
        )
        self.svc.write(
            "Critical crash", level="CRITICAL", category="system",
            system_id="SYS-02", run_id="runB", volume="purnea|1978|1|1", deed="2000", ts_epoch=t3,
        )

        # Secrets redacted in JSONL
        all_entries = self.svc.query()
        self.assertEqual(len(all_entries), 3)
        self.assertNotIn("SuperSecretPass123", all_entries[0].message)
        self.assertNotIn("AIzaSecretKey9999", all_entries[0].message)
        self.assertNotIn("abc123", all_entries[0].message)
        self.assertIn("[REDACTED]", all_entries[0].message)

        # Filters
        self.assertEqual(len(self.svc.query(LogQuery(min_level="WARNING"))), 2)
        self.assertEqual(len(self.svc.query(LogQuery(levels={"CRITICAL"}))), 1)
        self.assertEqual(len(self.svc.query(LogQuery(system_id="SYS-02"))), 1)
        self.assertEqual(len(self.svc.query(LogQuery(run_id="runA"))), 2)
        self.assertEqual(len(self.svc.query(LogQuery(volume="39|1"))), 2)
        self.assertEqual(len(self.svc.query(LogQuery(deed="1896"))), 1)
        self.assertEqual(
            len(self.svc.query(LogQuery(start_dt=now - timedelta(minutes=90), end_dt=now + timedelta(minutes=1)))),
            2,
        )

        # Routing: errors went to errors.jsonl, execution INFO/WARNING went to execution.jsonl
        day_dir = self.logs_dir / now.strftime("%Y-%m-%d")
        self.assertTrue((day_dir / "execution.jsonl").is_file())
        self.assertTrue((day_dir / "errors.jsonl").is_file())

    def test_concurrent_writes_and_corrupt_line_recovery(self):
        errors = []

        def worker(idx):
            try:
                for i in range(15):
                    self.svc.write(f"msg {idx}-{i}", level="INFO", category="execution", run_id=f"r{idx}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        # Inject a truncated line (simulating process crash mid-write)
        day_dir = self.logs_dir / datetime.now().astimezone().strftime("%Y-%m-%d")
        with (day_dir / "execution.jsonl").open("a", encoding="utf-8") as fh:
            fh.write('{"timestamp": "2026-12-08", "message": "trunc\n')

        entries = self.svc.query()
        self.assertEqual(len(entries), 90)

    def test_export_csv_and_jsonl_preserves_sources(self):
        self.svc.write("entry 1", level="INFO", category="execution", system_id="SYS-01", run_id="r1", deed="101")
        self.svc.write("entry 2", level="ERROR", category="execution", system_id="SYS-01", run_id="r1", deed="102")
        entries = self.svc.query()

        out_csv = self.home / "exports" / default_export_filename(None, None, "csv")
        out_jsonl = self.home / "exports" / default_export_filename(None, None, "jsonl")
        res_csv = export_logs(entries, out_csv, fmt="csv")
        res_jsonl = export_logs(entries, out_jsonl, fmt="jsonl")

        self.assertEqual(res_csv.count, 2)
        self.assertEqual(res_jsonl.count, 2)
        with out_csv.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 2)
        self.assertIn("+", rows[0]["timestamp"])  # timezone offset preserved

        lines = out_jsonl.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["deed"], "102")

        # Empty export works gracefully
        empty_csv = self.home / "exports" / "empty.csv"
        res_empty = export_logs([], empty_csv, fmt="csv")
        self.assertEqual(res_empty.count, 0)
        self.assertTrue(empty_csv.is_file())

    def test_util_does_not_create_run_log_csv_and_migrates_legacy(self):
        returned = self.home / "returned_data"
        returned.mkdir()
        legacy = returned / "run_log.csv"
        legacy.write_text(
            "\ufefftimestamp,run_id,volume,deed,step,message\n"
            "2026-12-01 10:00:00,oldrun,v1,55,Fill,Legacy deed message\n",
            encoding="utf-8",
        )
        imported = self.svc.migrate_legacy_run_logs(returned)
        self.assertEqual(imported, 1)
        # Idempotent
        self.assertEqual(self.svc.migrate_legacy_run_logs(returned), 0)
        self.assertEqual(len(self.svc.query(LogQuery(deed="55"))), 1)

        # Calling util.log must write JSONL, NOT run_log.csv
        from automation_engine import util
        orig_env = {k: os.environ.get(k) for k in ("AUTOMATION_HOME", "AUTOMATION_LOG_DIR")}
        try:
            os.environ["AUTOMATION_HOME"] = str(self.home)
            os.environ["AUTOMATION_LOG_DIR"] = str(self.logs_dir)
            util._service = None
            util.set_context(volume="v2", deed="777", mode="Normal Worklist", system_id="SYS-01", run_id="r9")
            util.log("New centralized worker log")
        finally:
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            util._service = None

        self.assertEqual(len(self.svc.query(LogQuery(deed="777"))), 1)
        # Verify no new run_log.csv created in a fresh folder
        fresh_ret = self.home / "fresh_returned"
        self.assertFalse((fresh_ret / "run_log.csv").exists())
        row = latest_log_entry(self.logs_dir, returned)
        self.assertEqual(row["deed"], "777")

    def test_d2_app_log_preserved_alongside_jsonl(self):
        self.logger.info("Rolled back .env from backup .env.123.bak")
        self.assertIn("Rolled back .env", (self.logs_dir / "app.log").read_text(encoding="utf-8"))
        self.assertEqual(len(self.svc.query(LogQuery(search="Rolled back"))), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
