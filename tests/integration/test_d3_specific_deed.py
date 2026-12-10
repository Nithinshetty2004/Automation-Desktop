import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.core.deed_lookup import DeedLookupError, find_deed_hint, parse_deed_no  # noqa: E402
from automation_engine.session import StopRun  # noqa: E402


class DeedLookupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.out_dir = self.home / "downloads"
        self.returned_dir = self.home / "returned_data"
        self.out_dir.mkdir()
        self.returned_dir.mkdir()
        self.records = [
            {
                "registration_office": "Purnea Sadar",
                "volume_year": "1977",
                "volume_no": "39",
                "book_no": "1",
            },
            {
                "registration_office": "Purnea Sadar",
                "volume_year": "1978",
                "volume_no": "40",
                "book_no": "1",
            },
        ]

    def tearDown(self):
        self._tmp.cleanup()

    def test_parse_deed_no(self):
        self.assertIsNone(parse_deed_no(None))
        self.assertIsNone(parse_deed_no(""))
        self.assertIsNone(parse_deed_no("   "))
        self.assertEqual(parse_deed_no("  1896  "), "1896")
        for bad in ("abc", "0", "-12", "1896,1897", "12.5"):
            with self.assertRaises(DeedLookupError):
                parse_deed_no(bad)

    def test_find_deed_hint_from_meta_state_and_report(self):
        deed_dir = self.out_dir / "deed_1896_1977_vol58963"
        deed_dir.mkdir()
        (deed_dir / "meta.json").write_text(
            json.dumps({
                "doct_no": "1896",
                "volume_id": "58963",
                "list_row": ["5", "Purnea Sadar (3900)", "1977", "39", "1"],
                "list_status": "P",
            }),
            encoding="utf-8",
        )
        hint = find_deed_hint("1896", self.records, self.out_dir, self.returned_dir)
        self.assertIsNotNone(hint)
        self.assertEqual(hint.volume_signature, "purnea sadar|1977|39|1")
        self.assertEqual(hint.preferred_status, "P")

        # Remove meta.json -> fall back to state.json
        (deed_dir / "meta.json").unlink()
        (self.out_dir / "state.json").write_text(
            json.dumps({"deeds": {"purnea sadar|1978|40|1#2001": {"status": "needs_review"}}, "volumes": {}}),
            encoding="utf-8",
        )
        hint2 = find_deed_hint("2001", self.records, self.out_dir, self.returned_dir)
        self.assertIsNotNone(hint2)
        self.assertEqual(hint2.volume_signature, "purnea sadar|1978|40|1")

        # Unknown deed returns None
        self.assertIsNone(find_deed_hint("99999", self.records, self.out_dir, self.returned_dir))


class RunnerSpecificDeedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.out_dir = self.home / "downloads"
        self.returned_dir = self.home / "returned_data"
        self.out_dir.mkdir()
        self.returned_dir.mkdir()

        # Import runner safely with mocked browser/playwright/config dependencies
        self.env_patch = mock.patch.dict(os.environ, {
            "PORTAL_USERNAME": "u",
            "PORTAL_PASSWORD": "p",
            "OUT_DIR": str(self.out_dir),
            "RETURNED_DIR": str(self.returned_dir),
            "AUTOMATION_HOME": str(self.home),
            "AUTOMATION_LOG_DIR": str(self.home / "logs"),
            "ONLY_VOLUMES": "39",
            "LIST_ORDER": "P,I",
            "DEED_NO": "",
            "MAX_DEEDS": "0",
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        import numpy  # noqa: F401
        import openpyxl  # noqa: F401

        stubs = {
            "playwright": mock.MagicMock(),
            "playwright.sync_api": mock.MagicMock(),
            "automation_engine.browser": mock.MagicMock(),
            "automation_engine.login": mock.MagicMock(),
            "automation_engine.extract": mock.MagicMock(),
            "automation_engine.fill": mock.MagicMock(),
            "automation_engine.forms": mock.MagicMock(),
            "automation_engine.excel.thana": mock.MagicMock(),
        }
        stubs["automation_engine.login"].login.return_value = True
        stubs["automation_engine.browser"].launch_or_attach.return_value = (mock.MagicMock(), mock.MagicMock())
        with mock.patch.dict(sys.modules, stubs):
            import automation_engine
            for name in (
                "runner", "deed", "navigation", "returned",
                "config", "control", "state", "util",
            ):
                sys.modules.pop(f"automation_engine.{name}", None)
                if hasattr(automation_engine, name):
                    delattr(automation_engine, name)
            from automation_engine import deed, runner
            self.runner = runner
            self.deed = deed

    def tearDown(self):
        self._tmp.cleanup()

    def test_invalid_deed_no_fails_safely_without_worklist(self):
        with mock.patch.dict(os.environ, {"DEED_NO": "not-a-deed"}), \
             mock.patch.object(self.runner, "prepare_worklist") as prep:
            with self.assertRaises(StopRun):
                self.runner.run()
            prep.assert_not_called()

    def test_unknown_deed_no_fails_without_normal_fallback(self):
        records = [
            {"registration_office": "Purnea Sadar", "volume_year": "1977", "volume_no": "39", "book_no": "1"}
        ]
        with mock.patch.dict(os.environ, {"DEED_NO": "99999"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["5", "Purnea Sadar", "1977", "39", "1"])), \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("empty")) as dl_mock, \
             mock.patch.object(self.runner, "_handle_deed") as handle_mock:
            with self.assertRaises(StopRun):
                self.runner.run()
            handle_mock.assert_not_called()
            # Every call targeted 99999 specifically
            for call in dl_mock.call_args_list:
                self.assertEqual(call.kwargs.get("target_deed"), "99999")

    def test_valid_deed_no_processes_only_that_deed_and_respects_duplicates(self):
        records = [
            {"registration_office": "Purnea Sadar", "volume_year": "1977", "volume_no": "39", "book_no": "1"},
            {"registration_office": "Purnea Sadar", "volume_year": "1978", "volume_no": "40", "book_no": "1"},
        ]
        # With ONLY_VOLUMES unset, hint points directly to volume 40
        (self.out_dir / "state.json").write_text(
            json.dumps({"deeds": {"purnea sadar|1978|40|1#2001": {"status": "needs_review"}}, "volumes": {}}),
            encoding="utf-8",
        )
        folder = self.out_dir / "deed_2001_1978_vol99"
        folder.mkdir()

        with mock.patch.object(self.runner, "ONLY_VOLUMES", []), \
             mock.patch.dict(os.environ, {"DEED_NO": "2001"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["1", "Purnea Sadar", "1978", "40", "1"])) as find_row, \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("deed", deed="2001", folder=folder)) as dl_mock, \
             mock.patch.object(self.runner, "_handle_deed", return_value=False) as handle_mock:
            self.runner.run()
            self.assertEqual(find_row.call_count, 1)
            self.assertEqual(find_row.call_args[0][1]["volume_no"], "40")
            dl_mock.assert_called_once()
            self.assertEqual(dl_mock.call_args.kwargs.get("target_deed"), "2001")
            handle_mock.assert_called_once()

        # Already submitted deed is blocked by duplicate protection
        (self.out_dir / "state.json").write_text(
            json.dumps({"deeds": {"purnea sadar|1978|40|1#2001": {"status": "submitted"}}, "volumes": {}}),
            encoding="utf-8",
        )
        with mock.patch.object(self.runner, "ONLY_VOLUMES", []), \
             mock.patch.dict(os.environ, {"DEED_NO": "2001"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "_handle_deed") as handle_mock:
            with self.assertRaises(StopRun):
                self.runner.run()
            handle_mock.assert_not_called()

    def test_only_volumes_and_deed_no_work_together(self):
        records = [
            {"registration_office": "Purnea Sadar", "volume_year": "1977", "volume_no": "39", "book_no": "1"},
            {"registration_office": "Purnea Sadar", "volume_year": "1978", "volume_no": "40", "book_no": "1"},
        ]
        # Even if state.json mentions 2001 in volume 40, ONLY_VOLUMES=39 restricts search strictly to volume 39
        (self.out_dir / "state.json").write_text(
            json.dumps({"deeds": {"purnea sadar|1978|40|1#2001": {"status": "needs_review"}}, "volumes": {}}),
            encoding="utf-8",
        )
        folder = self.out_dir / "deed_2001_1977_vol39"
        folder.mkdir()

        with mock.patch.object(self.runner, "ONLY_VOLUMES", ["39"]), \
             mock.patch.dict(os.environ, {"DEED_NO": "2001"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["5", "Purnea Sadar", "1977", "39", "1"])) as find_row, \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("deed", deed="2001", folder=folder)) as dl_mock, \
             mock.patch.object(self.runner, "_handle_deed", return_value=False) as handle_mock:
            self.runner.run()
            self.assertEqual(find_row.call_count, 1)
            self.assertEqual(find_row.call_args[0][1]["volume_no"], "39")
            self.assertEqual(dl_mock.call_args.kwargs.get("target_deed"), "2001")
            handle_mock.assert_called_once()

        # When not found inside ONLY_VOLUMES=39, fails without falling back to volume 40
        with mock.patch.object(self.runner, "ONLY_VOLUMES", ["39"]), \
             mock.patch.dict(os.environ, {"DEED_NO": "2001"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["5", "Purnea Sadar", "1977", "39", "1"])) as find_row, \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("empty")), \
             mock.patch.object(self.runner, "_handle_deed") as handle_mock:
            with self.assertRaises(StopRun):
                self.runner.run()
            self.assertTrue(all(c.args[1]["volume_no"] == "39" for c in find_row.call_args_list))
            handle_mock.assert_not_called()

    def test_empty_deed_no_uses_normal_worklist_flow(self):
        records = [
            {"registration_office": "Purnea Sadar", "volume_year": "1977", "volume_no": "39", "book_no": "1"},
        ]
        with mock.patch.dict(os.environ, {"DEED_NO": ""}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "run_volume") as run_vol_mock:
            self.runner.run()
            run_vol_mock.assert_called_once()

    def test_specific_deed_safe_restart_applies_only_after_exit(self):
        from app.core.applog import AppLogger
        from app.core.controller import RunState
        from app.core.env_service import EnvService
        from app.core.excel_service import ExcelService
        from app.core.paths import Paths
        from app.core.safe_restart import SafeRestartService
        from tests.integration.test_d2_safe_restart import FakeController, SpyChromeManager

        env_path = self.home / ".env"
        env_path.write_text("PORTAL_USERNAME='u'\nPORTAL_PASSWORD='p'\nSYSTEM_ID=SYS-01\n", encoding="utf-8")
        paths = Paths(self.home)
        logger = AppLogger(paths.app_log_file, logs_dir=paths.logs_dir, env_path=env_path)
        ctl = FakeController(paths)
        env_svc = EnvService(env_path, ROOT / "config" / ".env.example", paths.backups_dir, logger=logger)
        excel_svc = ExcelService(self.home, paths.backups_dir, logger=logger)
        sr = SafeRestartService(ctl, env_svc, excel_svc, chrome_manager=SpyChromeManager(), logger=logger, auto_thread=False)

        ctl.start()
        doc = env_svc.load()
        res = sr.apply_env_change(doc, {**doc.values, "DEED_NO": "1896"})
        self.assertTrue(res.restart_pending)
        self.assertNotIn("DEED_NO", env_svc.load().values)

        ctl.state = RunState.STOPPED
        sr.tick()
        self.assertEqual(env_svc.load().values.get("DEED_NO"), "1896")
        self.assertEqual(ctl.state, RunState.RUNNING)

    def test_submitted_specific_deed_removes_deed_no_and_honors_continue_flag(self):
        from dotenv import dotenv_values

        records = [
            {"registration_office": "Purnea Sadar", "volume_year": "1977", "volume_no": "39", "book_no": "1"},
        ]
        folder = self.out_dir / "deed_1896_1977_vol58963"
        folder.mkdir(parents=True, exist_ok=True)
        env_file = self.home / ".env"

        def _fake_handle_submitted(page, state, sig, out, status):
            state.mark(sig, out.deed, "submitted")
            return False

        def _fake_handle_review(page, state, sig, out, status):
            state.mark(sig, out.deed, "needs_review", "check notes")
            return False

        # Case 1: needs_review -> DEED_NO kept and normal worklist does NOT run
        env_file.write_text("PORTAL_USERNAME='u'\nPORTAL_PASSWORD='p'\nDEED_NO=\"1896\"\nCONTINUE_AFTER_DEED=\"true\"\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"DEED_NO": "1896", "CONTINUE_AFTER_DEED": "true"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["5", "Purnea Sadar", "1977", "39", "1"])), \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("deed", deed="1896", folder=folder)), \
             mock.patch.object(self.runner, "_handle_deed", side_effect=_fake_handle_review), \
             mock.patch.object(self.runner, "run_volume") as run_vol:
            self.runner.run()
            run_vol.assert_not_called()
        self.assertEqual(dotenv_values(env_file).get("DEED_NO"), "1896")

        # Case 2: submitted with CONTINUE_AFTER_DEED=false -> removes DEED_NO and stops
        (self.out_dir / "state.json").unlink(missing_ok=True)
        env_file.write_text("PORTAL_USERNAME='u'\nPORTAL_PASSWORD='p'\nDEED_NO=\"1896\"\nCONTINUE_AFTER_DEED=\"false\"\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"DEED_NO": "1896", "CONTINUE_AFTER_DEED": "false"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["5", "Purnea Sadar", "1977", "39", "1"])), \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("deed", deed="1896", folder=folder)), \
             mock.patch.object(self.runner, "_handle_deed", side_effect=_fake_handle_submitted), \
             mock.patch.object(self.runner, "run_volume") as run_vol:
            self.runner.run()
            run_vol.assert_not_called()
        self.assertNotIn("DEED_NO", dotenv_values(env_file))

        # Case 3: submitted with CONTINUE_AFTER_DEED=true -> removes DEED_NO and continues normal worklist
        (self.out_dir / "state.json").unlink(missing_ok=True)
        env_file.write_text("PORTAL_USERNAME='u'\nPORTAL_PASSWORD='p'\nDEED_NO=\"1896\"\nCONTINUE_AFTER_DEED=\"true\"\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"DEED_NO": "1896", "CONTINUE_AFTER_DEED": "true"}), \
             mock.patch.object(self.runner, "prepare_worklist", return_value=records), \
             mock.patch.object(self.runner, "thana"), \
             mock.patch.object(self.runner, "launch_or_attach", return_value=(mock.MagicMock(), mock.MagicMock())), \
             mock.patch.object(self.runner, "login", return_value=True), \
             mock.patch.object(self.runner, "find_worklist_row", return_value=(mock.MagicMock(), ["5", "Purnea Sadar", "1977", "39", "1"])), \
             mock.patch.object(self.runner, "process_volume", return_value=self.deed.Outcome("ready")), \
             mock.patch.object(self.runner, "download_next", return_value=self.deed.Outcome("deed", deed="1896", folder=folder)), \
             mock.patch.object(self.runner, "_handle_deed", side_effect=_fake_handle_submitted), \
             mock.patch.object(self.runner, "return_to_list"), \
             mock.patch.object(self.runner, "run_volume") as run_vol:
            self.runner.run()
            run_vol.assert_called_once()
        self.assertNotIn("DEED_NO", dotenv_values(env_file))
        self.assertEqual(dotenv_values(env_file).get("CONTINUE_AFTER_DEED"), "true")


if __name__ == "__main__":
    unittest.main(verbosity=2)
