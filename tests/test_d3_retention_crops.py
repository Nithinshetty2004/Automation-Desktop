import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.applog import AppLogger  # noqa: E402
from app.core.controller import RunState  # noqa: E402
from app.core.crops_cleanup import CropsCleanupService  # noqa: E402
from app.core.log_retention import LogRetentionService  # noqa: E402


class LogRetentionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.logs_dir = self.home / "logs"
        self.control_dir = self.home / "control"
        self.logs_dir.mkdir()
        self.control_dir.mkdir()
        self.logger = AppLogger(self.logs_dir / "app.log", logs_dir=self.logs_dir, env_path=self.home / ".env")
        self.now_wall = time.time()

    def tearDown(self):
        self._tmp.cleanup()

    def _touch_with_age(self, path: Path, age_hours: float) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"message": "x"}\n', encoding="utf-8")
        ts = self.now_wall - age_hours * 3600.0
        os.utime(path, (ts, ts))
        return path

    def test_deletes_older_than_96h_and_preserves_recent_active_and_external(self):
        old_day = (datetime.fromtimestamp(self.now_wall).astimezone() - timedelta(days=5)).strftime("%Y-%m-%d")
        recent_day = (datetime.fromtimestamp(self.now_wall).astimezone() - timedelta(days=2)).strftime("%Y-%m-%d")
        today_day = datetime.fromtimestamp(self.now_wall).astimezone().strftime("%Y-%m-%d")

        old_jsonl = self._touch_with_age(self.logs_dir / old_day / "execution.jsonl", 97.0)
        old_term = self._touch_with_age(self.logs_dir / "terminal_old.log", 120.0)
        recent_jsonl = self._touch_with_age(self.logs_dir / recent_day / "execution.jsonl", 48.0)
        today_old_mtime = self._touch_with_age(self.logs_dir / today_day / "system.jsonl", 100.0)
        active_term = self._touch_with_age(self.logs_dir / "terminal_active.log", 100.0)
        (self.control_dir / "worker.json").write_text(json.dumps({"log_file": "logs/terminal_active.log"}))

        app_log = self._touch_with_age(self.logs_dir / "app.log", 200.0)
        external_export = self._touch_with_age(self.home / "exports" / "Automation_Logs.csv", 200.0)
        backup_file = self._touch_with_age(self.home / "backups" / ".env.bak", 200.0)

        svc = LogRetentionService(
            self.logs_dir, control_dir=self.control_dir, retention_hours=96.0,
            logger=self.logger, clock=lambda: self.now_wall,
        )
        rep = svc.cleanup_once()

        self.assertFalse(old_jsonl.exists())
        self.assertFalse(old_term.exists())
        self.assertFalse((self.logs_dir / old_day).exists())  # empty old folder removed
        self.assertTrue(recent_jsonl.exists())
        self.assertTrue(today_old_mtime.exists())
        self.assertTrue(active_term.exists())
        self.assertTrue(app_log.exists())
        self.assertTrue(external_export.exists())
        self.assertTrue(backup_file.exists())
        self.assertEqual(len(rep.deleted), 2)

    def test_locked_file_skipped_and_periodic_scheduler(self):
        old_day = (datetime.fromtimestamp(self.now_wall).astimezone() - timedelta(days=6)).strftime("%Y-%m-%d")
        locked = self._touch_with_age(self.logs_dir / old_day / "errors.jsonl", 110.0)

        svc = LogRetentionService(
            self.logs_dir, retention_hours=96.0, logger=self.logger, clock=lambda: self.now_wall,
        )
        with mock.patch("pathlib.Path.open", side_effect=PermissionError("locked")):
            rep = svc.cleanup_once()
        self.assertTrue(locked.exists())
        self.assertTrue(any("locked" in s for s in rep.skipped))

        # Periodic timer runs and stops cleanly
        svc.start_periodic(interval_s=0.05)
        time.sleep(0.15)
        svc.stop()
        self.assertFalse(locked.exists())


class CropsCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.crops_dir = self.home / "data_process" / "crops"
        self.crops_dir.mkdir(parents=True)
        self.logs_dir = self.home / "logs"
        self.logger = AppLogger(self.logs_dir / "app.log", logs_dir=self.logs_dir, env_path=self.home / ".env")
        self.mono = [0.0]
        self.wall = [10000.0]

    def tearDown(self):
        self._tmp.cleanup()

    def _make_crop_dir(self, stem: str, age_s: float = 300.0) -> Path:
        d = self.crops_dir / stem
        d.mkdir(parents=True, exist_ok=True)
        img = d / "properties.png"
        img.write_bytes(b"PNG")
        ts = self.wall[0] - age_s
        os.utime(img, (ts, ts))
        os.utime(d, (ts, ts))
        return d

    def test_elapsed_60_min_schedule_and_single_scheduler_on_reattach(self):
        svc = CropsCleanupService(
            self.crops_dir, logger=self.logger, interval_s=3600.0, active_grace_s=60.0,
            clock=lambda: self.mono[0], wall_clock=lambda: self.wall[0], auto_thread=False,
        )
        old_crop = self._make_crop_dir("58963_1895_1977", age_s=500.0)

        # Stopped -> no cleanup
        svc.sync_worker(RunState.STOPPED)
        self.mono[0] = 4000.0
        self.assertFalse(svc.tick())
        self.assertTrue(old_crop.exists())

        # Start worker -> starts elapsed clock at 4000.0
        svc.sync_worker(RunState.RUNNING, system_id="SYS-01", run_id="r1")
        # Repeated sync (reattach) does not reset clock or duplicate scheduler
        self.mono[0] = 5000.0
        svc.sync_worker(RunState.RUNNING, system_id="SYS-01", run_id="r1")
        self.assertFalse(svc.tick())
        self.assertTrue(old_crop.exists())

        # At 4000 + 3600 = 7600s -> triggers cleanup
        self.mono[0] = 7600.0
        self.assertTrue(svc.tick())
        self.assertFalse(old_crop.exists())

        # Stop worker -> stops cleanup
        old_crop2 = self._make_crop_dir("58963_1896_1977", age_s=500.0)
        svc.sync_worker(RunState.STOPPED)
        self.mono[0] = 20000.0
        self.assertFalse(svc.tick())
        self.assertTrue(old_crop2.exists())

    def test_preserves_active_locked_and_external_files(self):
        svc = CropsCleanupService(
            self.crops_dir, logger=self.logger, interval_s=60.0, active_grace_s=60.0,
            clock=lambda: self.mono[0], wall_clock=lambda: self.wall[0], auto_thread=False,
        )
        active_lock_crop = self._make_crop_dir("100_1_1980", age_s=500.0)
        (self.crops_dir / ".active_100_1_1980.lock").write_text(
            json.dumps({"pid": os.getpid(), "stem": "100_1_1980"}), encoding="utf-8",
        )

        in_use_crop = self._make_crop_dir("100_2_1980", age_s=500.0)
        (in_use_crop / ".in_use").write_text(str(os.getpid()), encoding="utf-8")

        recent_crop = self._make_crop_dir("100_3_1980", age_s=10.0)
        stale_crop = self._make_crop_dir("100_4_1980", age_s=500.0)

        outside_file = self.home / "downloads" / "keep.pdf"
        outside_file.parent.mkdir(parents=True)
        outside_file.write_bytes(b"PDF")

        # Locked file inside stale crop2 skipped and retried next cycle
        locked_crop = self._make_crop_dir("100_5_1980", age_s=500.0)
        real_open = Path.open

        def selective_open(p, mode="r", *a, **kw):
            if "100_5_1980" in str(p) and "r+b" in mode:
                raise PermissionError("in use")
            return real_open(p, mode, *a, **kw)

        with mock.patch.object(Path, "open", selective_open):
            rep = svc.cleanup_once(system_id="SYS-01", run_id="r1")

        self.assertTrue(active_lock_crop.exists())
        self.assertTrue(in_use_crop.exists())
        self.assertTrue(recent_crop.exists())
        self.assertFalse(stale_crop.exists())
        self.assertTrue(locked_crop.exists())
        self.assertTrue(outside_file.exists())
        self.assertGreaterEqual(rep.files_deleted, 1)
        self.assertGreaterEqual(rep.files_skipped, 4)

        # Next cycle deletes previously locked file once unlocked
        rep2 = svc.cleanup_once(system_id="SYS-01", run_id="r1")
        self.assertFalse(locked_crop.exists())
        self.assertGreaterEqual(rep2.files_deleted, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
