import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.core import access  # noqa: E402
from app.core.applog import AppLogger  # noqa: E402
from app.core.controller import Controller, RunState, Snapshot  # noqa: E402
from app.core.env_service import EnvService  # noqa: E402
from app.core.excel_service import ExcelKind, ExcelService  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.core.safe_restart import RestartPhase, SafeRestartService  # noqa: E402

FAKE = [sys.executable, str(ROOT / "tests" / "fake_worker.py")]


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def make_worklist(path: Path, count: int) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.append(["S. No.", "Registration Office", "Volume Year", "Volume No.", "Book No.", "Deed Count", "Request Type"])
    for i in range(1, count + 1):
        ws.append([i, "Purnea Sadar", 1980, i, 1, 2, "NEW"])
    wb.save(path)
    wb.close()
    return path


class SpyChromeManager:
    def __init__(self):
        self.calls = []

    def close_automation_chrome(self, old_env, home):
        self.calls.append((dict(old_env), Path(home)))
        return 1


class FakeController:
    """Fast deterministic fake worker abstraction for timeout, rollback, and duplicate-request tests."""

    def __init__(self, paths: Paths):
        self.paths = paths
        self.state = RunState.STOPPED
        self.last_exit_code = None
        self.stop_calls = 0
        self.cancel_calls = 0
        self.force_calls = 0
        self.start_calls = 0
        self.manual_calls = 0

    def start(self):
        if self.state != RunState.STOPPED:
            raise RuntimeError("already running")
        self.start_calls += 1
        self.last_exit_code = None
        self.state = RunState.RUNNING

    def stop(self):
        self.stop_calls += 1
        if self.state == RunState.RUNNING:
            self.state = RunState.STOPPING

    def cancel_stop(self):
        self.cancel_calls += 1
        if self.state == RunState.STOPPING:
            self.state = RunState.RUNNING

    def confirm_manual(self):
        self.manual_calls += 1
        if self.state == RunState.WAITING_MANUAL:
            self.state = RunState.RUNNING

    def force_stop(self):
        self.force_calls += 1
        self.last_exit_code = 1
        self.state = RunState.STOPPED

    def recent_output(self, max_bytes=64 * 1024):
        return ""

    def poll(self):
        return ""

    def snapshot(self):
        return Snapshot(
            state=self.state,
            stop_requested=(self.state == RunState.STOPPING),
            exit_code=self.last_exit_code,
            system_id=self.paths.system_id,
        )


class SafeRestartRealWorkerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / ".env").write_text(
            "PORTAL_USERNAME='u1'\nPORTAL_PASSWORD='p1'\nMAX_DEEDS=\"50\"\nSYSTEM_ID=SYS-01\n",
            encoding="utf-8",
        )
        make_worklist(self.home / "worklist.xlsx", 1)
        self.paths = Paths(self.home)
        self.logger = AppLogger(self.paths.app_log_file)
        self.chrome = SpyChromeManager()
        self.ctl = Controller(self.paths, command=FAKE)
        self.env_svc = EnvService(self.paths.env_file, ROOT / "config" / ".env.example", self.paths.backups_dir, logger=self.logger)
        self.excel_svc = ExcelService(self.home, self.paths.backups_dir, logger=self.logger)
        self.svc = SafeRestartService(
            self.ctl, self.env_svc, self.excel_svc,
            chrome_manager=self.chrome,
            logger=self.logger,
            graceful_timeout_s=10.0,
            startup_monitor_s=0.6,
            poll_interval_s=0.05,
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.svc.shutdown()
        self.ctl.force_stop()
        time.sleep(0.15)
        self._tmp.cleanup()

    def test_apply_while_stopped_keeps_worker_stopped(self):
        doc = self.env_svc.load()
        vals = dict(doc.values, MAX_DEEDS="25")
        res = self.svc.apply_env_change(doc, vals)
        self.assertTrue(res.applied_immediately)
        self.assertFalse(res.restarted)
        self.assertEqual(self.ctl.state, RunState.STOPPED)
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "25")
        self.assertEqual(self.chrome.calls, [])

    def test_graceful_stop_and_restart_running_worker(self):
        self.ctl.start()
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.RUNNING))

        doc = self.env_svc.load()
        vals = dict(doc.values, MAX_DEEDS="80")
        res = self.svc.apply_env_change(doc, vals)
        self.assertTrue(res.restart_pending)
        # File is NOT modified until worker exits
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "50")

        self.assertTrue(wait_for(lambda: self.svc.status().applied_count == 1))
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "80")
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.RUNNING))
        self.assertEqual(self.chrome.calls, [])

        # Wait for 0.6s startup monitoring window to settle to IDLE
        self.assertTrue(wait_for(lambda: self.svc.status().phase == RestartPhase.IDLE))

    def test_waits_for_manual_submission_before_restarting(self):
        os.environ["FAKE_MANUAL"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_MANUAL", None)
        self.ctl.start()
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.WAITING_MANUAL))

        new_wl = make_worklist(self.home / "new_wl.xlsx", 3)
        res = self.svc.apply_excel_upload(ExcelKind.WORKLIST, new_wl)
        self.assertTrue(res.restart_pending)
        self.assertEqual(self.svc.status().phase, RestartPhase.WAITING_MANUAL)

        time.sleep(0.5)
        # Must NOT interrupt manual wait or touch worklist.xlsx yet
        self.assertEqual(self.ctl.state, RunState.WAITING_MANUAL)
        self.assertEqual(self.excel_svc.inspect_current(ExcelKind.WORKLIST).row_count, 1)

        self.ctl.confirm_manual()
        self.assertTrue(wait_for(lambda: self.svc.status().applied_count == 1))
        self.assertEqual(self.excel_svc.inspect_current(ExcelKind.WORKLIST).row_count, 3)
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.RUNNING))


class SafeRestartStateMachineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / ".env").write_text(
            "PORTAL_USERNAME='u1'\nPORTAL_PASSWORD='p1'\nMAX_DEEDS=\"50\"\nDEBUG_PORT=9222\n",
            encoding="utf-8",
        )
        make_worklist(self.home / "worklist.xlsx", 1)
        self.paths = Paths(self.home)
        self.logger = AppLogger(self.paths.app_log_file)
        self.now = [0.0]
        self.chrome = SpyChromeManager()
        self.ctl = FakeController(self.paths)
        self.env_svc = EnvService(self.paths.env_file, ROOT / "config" / ".env.example", self.paths.backups_dir, logger=self.logger)
        self.excel_svc = ExcelService(self.home, self.paths.backups_dir, logger=self.logger)
        self.svc = SafeRestartService(
            self.ctl, self.env_svc, self.excel_svc,
            chrome_manager=self.chrome,
            logger=self.logger,
            graceful_timeout_s=1800.0,
            startup_monitor_s=60.0,
            clock=lambda: self.now[0],
            auto_thread=False,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_cancel_pending_restart(self):
        self.ctl.start()
        doc = self.env_svc.load()
        self.svc.apply_env_change(doc, dict(doc.values, MAX_DEEDS="99"))
        self.assertEqual(self.svc.status().phase, RestartPhase.STOPPING)

        self.assertTrue(self.svc.cancel_restart())
        self.assertEqual(self.svc.status().phase, RestartPhase.IDLE)
        self.assertEqual(self.ctl.state, RunState.RUNNING)
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "50")

    def test_timeout_continue_waiting_and_explicit_force_stop(self):
        self.ctl.start()
        doc = self.env_svc.load()
        self.svc.apply_env_change(doc, dict(doc.values, MAX_DEEDS="77"))

        self.now[0] = 1799.0
        self.svc.tick()
        self.assertEqual(self.svc.status().phase, RestartPhase.STOPPING)

        # Timeout expires -> NEVER force stops automatically
        self.now[0] = 1800.0
        self.svc.tick()
        self.assertEqual(self.svc.status().phase, RestartPhase.TIMED_OUT)
        self.assertEqual(self.ctl.force_calls, 0)
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "50")

        # Continue waiting extends window
        self.assertTrue(self.svc.continue_waiting())
        self.assertEqual(self.svc.status().phase, RestartPhase.STOPPING)
        self.now[0] = 3600.0
        self.svc.tick()
        self.assertEqual(self.svc.status().phase, RestartPhase.TIMED_OUT)

        # Explicit Force Stop confirmation
        self.assertTrue(self.svc.confirm_force_stop())
        self.assertEqual(self.ctl.force_calls, 1)
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "77")
        self.assertEqual(self.svc.status().phase, RestartPhase.MONITORING_STARTUP)

    def test_chrome_restarts_only_for_three_chrome_settings(self):
        self.ctl.start()
        doc = self.env_svc.load()
        self.svc.apply_env_change(doc, dict(doc.values, MAX_DEEDS="60"))
        self.ctl.state = RunState.STOPPED
        self.svc.tick()
        self.assertEqual(self.chrome.calls, [])

        self.now[0] += 65.0
        self.svc.tick()
        self.assertEqual(self.svc.status().phase, RestartPhase.IDLE)

        # Now change DEBUG_PORT
        doc2 = self.env_svc.load()
        self.svc.apply_env_change(doc2, dict(doc2.values, DEBUG_PORT="9333"))
        self.ctl.state = RunState.STOPPED
        self.svc.tick()
        self.assertEqual(len(self.chrome.calls), 1)
        self.assertEqual(self.chrome.calls[0][0]["DEBUG_PORT"], "9222")

    def test_duplicate_restart_requests_merge_without_duplicate_stop_or_start(self):
        self.ctl.start()
        doc = self.env_svc.load()
        self.svc.apply_env_change(doc, dict(doc.values, MAX_DEEDS="61"))
        wl2 = make_worklist(self.home / "wl2.xlsx", 2)
        wl3 = make_worklist(self.home / "wl3.xlsx", 4)
        self.svc.apply_excel_upload(ExcelKind.WORKLIST, wl2)
        self.svc.apply_excel_upload(ExcelKind.WORKLIST, wl3)

        self.assertEqual(self.ctl.stop_calls, 1)
        self.ctl.state = RunState.STOPPED
        self.svc.tick()

        self.assertEqual(self.ctl.start_calls, 2)  # initial start + single restart
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "61")
        self.assertEqual(self.excel_svc.inspect_current(ExcelKind.WORKLIST).row_count, 4)

    def test_startup_failure_rollback_preserves_failed_and_logs(self):
        self.ctl.start()
        doc = self.env_svc.load()
        self.svc.apply_env_change(doc, dict(doc.values, MAX_DEEDS="999"))
        self.ctl.state = RunState.STOPPED
        self.svc.tick()
        self.assertEqual(self.svc.status().phase, RestartPhase.MONITORING_STARTUP)

        # Simulate worker crash within 60 seconds
        self.now[0] += 10.0
        self.ctl.state = RunState.STOPPED
        self.ctl.last_exit_code = 1
        self.svc.tick()

        st = self.svc.status()
        self.assertEqual(st.phase, RestartPhase.STARTUP_FAILED)
        self.assertEqual(len(st.rollback_items), 1)
        self.assertIsNotNone(st.rollback_items[0].backup_path)
        # Never automatically rolled back before confirmation
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "999")

        report = self.svc.confirm_rollback()
        self.assertEqual(len(report.restored), 1)
        self.assertEqual(len(report.preserved_failed), 1)
        self.assertTrue(report.preserved_failed[0].exists())
        self.assertIn("999", report.preserved_failed[0].read_text(encoding="utf-8"))
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "50")
        log_text = self.paths.app_log_file.read_text(encoding="utf-8")
        self.assertIn("Rolled back .env", log_text)

    def test_rollback_does_not_overwrite_newer_user_changes(self):
        self.ctl.start()
        doc = self.env_svc.load()
        self.svc.apply_env_change(doc, dict(doc.values, MAX_DEEDS="999"))
        self.ctl.state = RunState.STOPPED
        self.svc.tick()

        self.now[0] += 5.0
        self.ctl.state = RunState.STOPPED
        self.ctl.last_exit_code = 1
        self.svc.tick()
        self.assertEqual(self.svc.status().phase, RestartPhase.STARTUP_FAILED)

        # User edits .env externally after failure
        self.paths.env_file.write_text(
            "PORTAL_USERNAME='u1'\nPORTAL_PASSWORD='p1'\nMAX_DEEDS=\"123\"\nDEBUG_PORT=9222\n",
            encoding="utf-8",
        )
        report = self.svc.confirm_rollback()
        self.assertEqual(report.restored, [])
        self.assertEqual(report.skipped_modified, [self.paths.env_file])
        self.assertEqual(self.env_svc.load().values["MAX_DEEDS"], "123")


if __name__ == "__main__":
    unittest.main(verbosity=2)
