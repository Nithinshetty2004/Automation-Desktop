import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("RETURNED_DIR", tempfile.mkdtemp())  # util.log writes its csv here, not into the project
sys.path.insert(0, str(ROOT))

from app.core import access, runstatus  # noqa: E402
from app.core import controller as controller_module  # noqa: E402
from app.core.controller import Controller, RunState  # noqa: E402
from app.core.paths import Paths, app_root, worker_command  # noqa: E402

FAKE = [sys.executable, str(ROOT / "tests" / "fake_worker.py")]


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.data = {
            "admin": access.hash_code("ADMN-1111-2222-3333"),
            "master": access.hash_code("MAST-AAAA-BBBB-CCCC"),
            "systems": {"SYS-01": access.hash_code("KEY1-AAAA-BBBB"), "SYS-02": access.hash_code("KEY2-CCCC-DDDD")},
        }
        self.backend = access.LocalBackend(self.data)

    def test_levels(self):
        v = self.backend.verify
        self.assertTrue(v(access.Level.ADMIN, "admn-1111-2222-3333"))
        self.assertTrue(v(access.Level.ADMIN, " ADMN 1111 2222 3333 "))
        self.assertFalse(v(access.Level.ADMIN, "KEY1-AAAA-BBBB"))
        self.assertTrue(v(access.Level.SYSTEM, "KEY1-AAAA-BBBB", "SYS-01"))
        self.assertFalse(v(access.Level.SYSTEM, "KEY1-AAAA-BBBB", "SYS-02"))
        self.assertFalse(v(access.Level.SYSTEM, "KEY1-AAAA-BBBB", None))
        self.assertFalse(v(access.Level.SYSTEM, "", "SYS-01"))
        self.assertTrue(v(access.Level.SYSTEM, "MAST-AAAA-BBBB-CCCC", "SYS-02"))
        self.assertTrue(v(access.Level.ADMIN, "MAST-AAAA-BBBB-CCCC"))

    def test_session_and_idle_lock(self):
        now = [0.0]
        s = access.AccessSession(self.backend, timeout_s=300, clock=lambda: now[0])
        self.assertFalse(s.has(access.Level.SYSTEM))
        self.assertFalse(s.unlock(access.Level.SYSTEM, "nope", "SYS-01"))
        self.assertTrue(s.unlock(access.Level.SYSTEM, "KEY1-AAAA-BBBB", "SYS-01"))
        self.assertTrue(s.has(access.Level.SYSTEM))
        self.assertFalse(s.has(access.Level.ADMIN))
        now[0] = 250; s.touch()
        now[0] = 500
        self.assertTrue(s.has(access.Level.SYSTEM))      # touched at 250, still inside 300s
        now[0] = 900
        self.assertFalse(s.has(access.Level.SYSTEM))     # idle 400s -> locked
        self.assertTrue(s.unlock(access.Level.ADMIN, "MAST-AAAA-BBBB-CCCC"))
        self.assertTrue(s.has(access.Level.MASTER) and s.has(access.Level.SYSTEM) and s.has(access.Level.ADMIN))
        s.lock()
        self.assertFalse(s.has(access.Level.MASTER))


class StatusTests(unittest.TestCase):
    def test_log_row_and_counts(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertIsNone(runstatus.last_log_row(d))
            (d / "run_log.csv").write_text(
                "\ufefftimestamp,run_id,volume,deed,step,message\n"
                '2026-12-08 10:00:00,r1,v1,5,Submit,"Submit: starting, deed 5"\n', encoding="utf-8")
            row = runstatus.last_log_row(d)
            self.assertEqual((row["volume"], row["deed"], row["message"]), ("v1", "5", "Submit: starting, deed 5"))
            report = d / "processing_report.csv"
            self.assertEqual(runstatus.report_counts(report), ({}, {}))
            report.write_text(
                "record_type,volume_signature,deed_no,status,detail,updated_at\n"
                "volume,a|1|1|1,,in_progress,,2026-12-08 10:00:00\n"
                "deed,a|1|1|1,1,submitted,,2026-12-08 10:00:00\n"
                "deed,a|1|1|1,2,submitted,,2026-12-08 10:01:00\n"
                'deed,a|1|1|1,3,needs_review,"x, y",2026-12-08 10:02:00\n', encoding="utf-8-sig")
            self.assertEqual(runstatus.report_counts(report),
                             ({"submitted": 2, "needs_review": 1}, {"in_progress": 1}))


class StateFileTests(unittest.TestCase):
    def _state(self, d, content):
        from automation_engine.state import State
        (d / "state.json").write_text(content, encoding="utf-8")
        return State(d / "state.json", d / "report.csv")

    def test_empty_whitespace_and_valid(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for content in ("", "  \n"):
                st = self._state(d, content)
                self.assertEqual(st.data["deeds"], {})
                st.mark("sig", 1, "submitted")                     # saving works afterwards
                self.assertEqual(json.loads((d / "state.json").read_text())["deeds"]["sig#1"]["status"], "submitted")
            st = self._state(d, json.dumps({"deeds": {"sig#9": {"status": "submitted"}}, "volumes": None}))
            self.assertTrue(st.tried("sig", 9))
            self.assertEqual(st.data["volumes"], {})

    def test_corrupt_is_set_aside(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            st = self._state(d, '{"deeds": {')
            self.assertEqual(st.data["deeds"], {})
            self.assertEqual(len(list(d.glob("state.corrupt_*.json"))), 1)
            self.assertFalse((d / "state.json").exists())


class DownloadTrackerTests(unittest.TestCase):
    def test_tracker_load(self):
        from unittest import mock
        stubs = {
            m: mock.MagicMock()
            for m in (
                "playwright",
                "playwright.sync_api",
                "automation_engine.browser",
                "automation_engine.deed",
                "automation_engine.login",
                "automation_engine.navigation",
            )
        }
        with mock.patch.dict(sys.modules, stubs):
            from automation_engine import download_only
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "done.json"
            self.assertEqual(download_only.Tracker(f).done, set())
            f.write_text("")
            self.assertEqual(download_only.Tracker(f).done, set())
            f.write_text('["a#1", "a#2"]')
            t = download_only.Tracker(f)
            self.assertTrue(t.tried("a", 1))
            t.finish("a", 3)
            self.assertEqual(download_only.Tracker(f).done, {"a#1", "a#2", "a#3"})
            f.write_text("[oops")
            self.assertEqual(download_only.Tracker(f).done, set())
            self.assertEqual(len(list(Path(d).glob("done.corrupt_*.json"))), 1)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / ".env").write_text("SYSTEM_ID=SYS-07\n")
        self.ctl = Controller(Paths(self.home), command=FAKE)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.ctl.force_stop()
        time.sleep(0.2)
        self._tmp.cleanup()

    def _running(self):
        self.ctl.start()
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.RUNNING), "never reached RUNNING")

    def test_development_worker_launches_from_project_root(self):
        controller = Controller(Paths(self.home))
        process = mock.Mock(pid=1234)
        process_info = mock.Mock()
        process_info.create_time.return_value = time.time()
        with mock.patch.object(controller_module.subprocess, "Popen", return_value=process) as launch, \
             mock.patch.object(controller_module.psutil, "Process", return_value=process_info):
            controller.start()

        self.assertEqual(launch.call_args.args[0], worker_command())
        self.assertEqual(launch.call_args.kwargs["cwd"], app_root())

    def test_missing_worker_executable_reports_launch_paths(self):
        missing_executable = self.home / "missing-worker.exe"
        controller = Controller(Paths(self.home), command=[str(missing_executable)])
        with mock.patch.object(controller_module.subprocess, "Popen", side_effect=FileNotFoundError(2, "missing")):
            with self.assertRaisesRegex(
                FileNotFoundError,
                r"executable=.*missing-worker\.exe \(exists=False\), working directory=.*\(exists=True\)",
            ):
                controller.start()

    def test_start_streams_output_and_snapshot(self):
        self.assertEqual(self.ctl.state, RunState.STOPPED)
        self._running()
        self.assertEqual(self.ctl.snapshot().system_id, "SYS-07")
        seen = []
        self.assertTrue(wait_for(lambda: "deed 2 done" in ("".join(seen) + "".join([seen.append(self.ctl.poll()) or ""]))))
        with self.assertRaises(RuntimeError):
            self.ctl.start()

    def test_graceful_stop_at_deed_boundary(self):
        self._running()
        time.sleep(0.6)
        self.ctl.stop()
        self.assertEqual(self.ctl.state, RunState.STOPPING)
        self.assertTrue(self.ctl.snapshot().stop_requested)
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.STOPPED))
        text = self.ctl.poll() + self.ctl.recent_output()
        self.assertIn("graceful exit", text)
        self.assertEqual(self.ctl.last_exit_code, 0)
        self.assertFalse((self.home / "control" / "stop.flag").exists())
        # every started deed finished
        starts = text.count(" start"); dones = text.count(" done")
        self.assertEqual(starts, dones)

    def test_cancel_stop(self):
        self._running()
        self.ctl.stop(); self.ctl.cancel_stop()
        time.sleep(0.8)
        self.assertEqual(self.ctl.state, RunState.RUNNING)

    def test_manual_confirm_flow(self):
        os.environ["FAKE_MANUAL"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_MANUAL", None)
        self._running()
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.WAITING_MANUAL), "no manual wait")
        self.ctl.stop()                       # stop request must not break the wait
        time.sleep(0.8)
        self.assertEqual(self.ctl.state, RunState.WAITING_MANUAL)
        self.ctl.confirm_manual()
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.STOPPED), "did not stop after confirm")
        self.assertIn("deed 2 done", self.ctl.recent_output())

    def test_force_stop(self):
        self._running()
        self.ctl.force_stop()
        self.assertEqual(self.ctl.state, RunState.STOPPED)

    def test_reattach_after_app_restart(self):
        self._running()
        other = Controller(Paths(self.home), command=FAKE)
        self.assertEqual(other.state, RunState.RUNNING)
        self.assertIn("fake worker up", other.recent_output())
        other.stop()
        self.assertTrue(wait_for(lambda: other.state == RunState.STOPPED))
        self.assertTrue(wait_for(lambda: self.ctl.state == RunState.STOPPED))

    def test_stale_flags_cleared_on_start(self):
        ctl_dir = self.home / "control"; ctl_dir.mkdir()
        (ctl_dir / "stop.flag").write_text("1")
        self._running()
        time.sleep(0.8)
        self.assertEqual(self.ctl.state, RunState.RUNNING)


if __name__ == "__main__":
    unittest.main(verbosity=2)
