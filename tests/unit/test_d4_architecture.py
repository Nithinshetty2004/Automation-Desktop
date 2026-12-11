import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core import paths as core_paths  # noqa: E402
from app.core.log_retention import LogRetentionService  # noqa: E402
from app.core.version import (  # noqa: E402
    DATA_SCHEMA_VERSION,
    SCHEMA_MARKER_FILE,
    ensure_data_schema_compatible,
    get_update_metadata,
    load_version_info,
)


class D4ArchitectureTests(unittest.TestCase):
    def test_all_restructured_modules_import_and_no_legacy_root_clutter(self):
        from scripts.check_imports import MODULES

        for name in MODULES:
            importlib.import_module(name)

        legacy_root_files = [
            "browser.py", "config.py", "control.py", "deed.py", "download_only.py",
            "extract.py", "fill.py", "Forms.py", "login.py", "navigation.py",
            "Returned.py", "runner.py", "session.py", "state.py", "thana.py",
            "util.py", "worklist.py", "fix_pdf_bytes.py",
        ]
        for rel in legacy_root_files:
            self.assertFalse((ROOT / rel).exists(), f"Legacy file still present at root: {rel}")

        self.assertTrue((ROOT / "resources" / "prompt.txt").is_file())
        self.assertTrue((ROOT / "resources" / "icons" / "icon.ico").is_file())
        self.assertTrue((ROOT / "resources" / "icons" / "icon.png").is_file())
        self.assertTrue((ROOT / "config" / ".env.example").is_file())
        self.assertTrue((ROOT / "VERSION").is_file())

    def test_frozen_data_dir_defaults_to_install_folder_and_seeding_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_local = Path(tmp) / "LocalAppData"
            fake_install = Path(tmp) / "Programs" / "Automation" / "Automation.exe"
            fake_install.parent.mkdir(parents=True)
            fake_install.touch()
            other_executable = fake_install.parent / "python.exe"
            other_executable.touch()

            env = {k: v for k, v in os.environ.items() if k != "AUTOMATION_HOME"}
            env["LOCALAPPDATA"] = str(fake_local)
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(core_paths, "is_frozen", return_value=True), \
                 mock.patch.object(sys, "executable", str(other_executable)), \
                 mock.patch.object(sys, "argv", [str(fake_install)]):
                home = core_paths.home_dir()
                self.assertEqual(home, (fake_install.parent / "data").resolve())
                self.assertEqual(core_paths.default_updates_dir(home), home / "updates")
                self.assertEqual(
                    core_paths.worker_command(),
                    [str(fake_install.resolve()), "--worker"],
                )
                self.assertEqual(
                    core_paths.processor_command("--input", "a.pdf"),
                    [str(fake_install.resolve()), "--processor", "--input", "a.pdf"],
                )

    def test_initialize_runtime_dirs_and_seed_env_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "data"
            p = core_paths.Paths(home)
            p.ensure_runtime_dirs()
            for sub in (
                "downloads", "returned_data", "crops", "chrome_profile",
                "logs", "backups", "access", "control", "captcha",
            ):
                self.assertTrue((home / sub).is_dir(), f"Missing runtime dir: {sub}")

            self.assertTrue(p.seed_env_if_missing())
            self.assertTrue(p.env_file.is_file())
            p.env_file.write_text("SYSTEM_ID=SYS-99\n", encoding="utf-8")
            self.assertFalse(p.seed_env_if_missing())
            self.assertEqual(p.env_file.read_text(encoding="utf-8"), "SYSTEM_ID=SYS-99\n")

    def test_version_metadata_and_schema_migration_rollback(self):
        info = load_version_info()
        self.assertEqual(info.app_name, "Automation")
        self.assertTrue(bool(info.version))
        meta = get_update_metadata()
        self.assertEqual(meta["data_schema_version"], DATA_SCHEMA_VERSION)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "data"
            p = core_paths.Paths(home)
            p.ensure_runtime_dirs()
            p.env_file.write_text("SYSTEM_ID=SYS-07\n", encoding="utf-8")
            marker = home / SCHEMA_MARKER_FILE
            marker.write_text(json.dumps({"schema_version": 0}), encoding="utf-8")

            # Simulated failing migration must roll back .env and preserve v0 marker
            def _boom(_home):
                (home / ".env").write_text("CORRUPTED", encoding="utf-8")
                raise RuntimeError("simulated migration failure")

            with self.assertRaises(RuntimeError):
                ensure_data_schema_compatible(home, p.backups_dir, migrators={1: _boom})
            self.assertEqual(p.env_file.read_text(encoding="utf-8"), "SYSTEM_ID=SYS-07\n")
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["schema_version"], 0)

            # Successful migration updates schema marker and keeps user data intact
            ensure_data_schema_compatible(home, p.backups_dir, migrators={1: lambda _h: None})
            self.assertEqual(
                json.loads(marker.read_text(encoding="utf-8"))["schema_version"],
                DATA_SCHEMA_VERSION,
            )

    def test_extract_uses_processor_mode_without_external_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "data"
            deed_dir = home / "downloads" / "deed_1_1980_vol2"
            deed_dir.mkdir(parents=True)
            pdf = deed_dir / "2_1_1980.pdf"
            pdf.write_bytes(b"%PDF-1.4\n%%EOF")
            (deed_dir / "meta.json").write_text(
                json.dumps({"volume_id": "2", "doct_no": "1", "presentation_year": "1980"}),
                encoding="utf-8",
            )
            fake_exe = Path(tmp) / "Programs" / "Automation.exe"
            fake_exe.parent.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(home), "LEGACY_JSON_FALLBACK": "false"}), \
                 mock.patch.object(core_paths, "is_frozen", return_value=True), \
                 mock.patch.object(sys, "executable", str(fake_exe)):
                sys.modules.pop("automation_engine.extract", None)
                from automation_engine import extract

                captured_cmd = []

                def _fake_run(cmd, **kwargs):
                    captured_cmd.extend(cmd)
                    (deed_dir / "2_1_1980_extracted.json").write_text(
                        json.dumps({
                            "Presentation Date": "01-01-1980",
                            "Registration Date": "02-01-1980",
                            "Parties": [
                                ["Executant", "Ram", "Shyam"],
                                ["Claimant", "Mohan", "Sohan"],
                            ],
                            "Properties": [["Kasba", "24", "10", "20"]],
                        }),
                        encoding="utf-8",
                    )
                    res = mock.MagicMock()
                    res.returncode = 0
                    res.stdout = ""
                    res.stderr = ""
                    return res

                with mock.patch.object(extract, "is_frozen", return_value=True), \
                     mock.patch.object(extract, "processor_command", return_value=[str(fake_exe), "--processor", "--input", str(pdf.resolve())]), \
                     mock.patch.object(extract.subprocess, "run", side_effect=_fake_run):
                    out_json = extract.ensure_extracted(deed_dir)

                self.assertEqual(captured_cmd[:2], [str(fake_exe), "--processor"])
                self.assertTrue(out_json.is_file())
                self.assertFalse(any(home.joinpath("crops").glob(".active_*.lock")))

    def test_retention_protects_non_log_directories_and_downloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "data"
            p = core_paths.Paths(home)
            p.ensure_runtime_dirs()

            protected = [
                p.env_file,
                p.worklist_file,
                p.thana_file,
                p.report_file,
                p.out_dir / "nested" / "deed.pdf",
                p.backups_dir / ".env.20260101.bak",
                p.chrome_profile_dir / "Default" / "Preferences",
                p.access_dir / "audit.json",
                p.crops_dir / "1_2_1980" / "parties.png",
                p.logs_dir / "custom_unknown.txt",
            ]
            for fp in protected:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("keep", encoding="utf-8")
                os.utime(fp, (1000, 1000))  # very old mtime

            old_jsonl = p.logs_dir / "2020-01-01" / "execution.jsonl"
            old_jsonl.parent.mkdir(parents=True, exist_ok=True)
            old_jsonl.write_text('{"message":"old"}\n', encoding="utf-8")
            os.utime(old_jsonl, (1000, 1000))

            svc = LogRetentionService(p.logs_dir, control_dir=p.control_dir, retention_hours=96.0)
            rep = svc.cleanup_once()
            self.assertIn("2020-01-01/execution.jsonl", rep.deleted)
            self.assertFalse(old_jsonl.exists())
            for fp in protected:
                self.assertTrue(fp.exists(), f"Retention unexpectedly touched protected file: {fp}")

    def test_extract_error_reporting_and_data_processor_shape_parsing(self):
        from automation_engine import extract
        from automation_engine.pdf import data_processor

        # 5-item JSON list allows None for Page No. From
        parsed = data_processor.parse_response(
            json.dumps([
                "01-01-1980",
                "02-01-1980",
                None,
                [["Executant", "Ram", "Shyam"]],
                [["Kasba", "24", "10", "20"]],
            ]),
            page_count=3,
        )
        self.assertEqual(parsed["Presentation Date"], "01-01-1980")
        self.assertEqual(parsed["Page No. From"], "")
        self.assertEqual(parsed["Page No. To"], "")

        # Empty or malformed JSON names exact shape problem instead of generic message
        with self.assertRaisesRegex(ValueError, "Fields not found: Presentation Date"):
            data_processor.parse_response("")
        with self.assertRaisesRegex(ValueError, "Page No. From \\(item 2\\) is int, expected text or null"):
            data_processor.parse_response(json.dumps(["01-01-1980", "02-01-1980", 123, [], []]))
        with self.assertRaisesRegex(ValueError, "Reply has 3 items"):
            data_processor.parse_response(json.dumps(["a", "b", []]))

        # extract.py extracts explicit Error:/WARNING: lines from processor output
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "data"
            deed_dir = home / "downloads" / "deed_1_1980_vol2"
            deed_dir.mkdir(parents=True)
            pdf = deed_dir / "2_1_1980.pdf"
            pdf.write_bytes(b"%PDF-1.4\n%%EOF")
            (deed_dir / "meta.json").write_text(
                json.dumps({"volume_id": "2", "doct_no": "1", "presentation_year": "1980"}),
                encoding="utf-8",
            )
            fail_res = mock.MagicMock(
                returncode=1,
                stdout="noise\nError: Reply fields were all empty: Presentation Date\nmore",
                stderr="WARNING: rate limited\n",
            )
            with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(home), "LEGACY_JSON_FALLBACK": "false"}), \
                 mock.patch.object(extract, "ATTEMPTS", 1), \
                 mock.patch.object(extract.subprocess, "run", return_value=fail_res):
                with self.assertRaises(extract.ExtractionError) as ctx:
                    extract.ensure_extracted(deed_dir)
                self.assertIn("Error: Reply fields were all empty", str(ctx.exception))
                self.assertIn("WARNING: rate limited", str(ctx.exception))

    def test_imports_succeed_without_env_and_credentials_checked_at_runtime(self):
        import subprocess
        from automation_engine import browser, config, login
        from automation_engine.session import StopRun

        # Subprocess simulates GitHub Actions checkout with no .env and unset credentials
        with tempfile.TemporaryDirectory() as tmp:
            clean_env = dict(os.environ)
            for key in ("PORTAL_USERNAME", "PORTAL_PASSWORD", "GEMINI_API_KEY", "CHROME_PATH"):
                clean_env.pop(key, None)
            clean_env["AUTOMATION_HOME"] = str(Path(tmp) / "empty_data")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "check_imports.py")],
                cwd=str(ROOT),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Verified 70 module imports cleanly.", proc.stdout)

            # Runtime credential check raises StopRun only when login / run starts
            login_cfg = sys.modules.get(login.get_portal_credentials.__module__, config)
            with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(Path(tmp) / "empty_data")}, clear=False), \
                 mock.patch.object(login_cfg, "USERNAME", ""), \
                 mock.patch.object(login_cfg, "PASSWORD", ""), \
                 mock.patch.object(login, "USERNAME", ""), \
                 mock.patch.object(login, "PASSWORD", ""):
                os.environ.pop("PORTAL_USERNAME", None)
                os.environ.pop("PORTAL_PASSWORD", None)
                with self.assertRaisesRegex(StopRun, "Missing PORTAL_USERNAME"):
                    login.login(mock.MagicMock(evaluate=mock.Mock(return_value=None)), force=True)

            # Runtime Chrome check raises StopRun only when launching Chrome without CHROME_PATH
            browser_cfg = sys.modules.get(browser.get_chrome_path.__module__, config)
            with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(Path(tmp) / "empty_data")}, clear=False), \
                 mock.patch.object(browser, "CHROME_PATH", ""), \
                 mock.patch.object(browser, "_cdp_up", return_value=False), \
                 mock.patch.object(browser.subprocess, "Popen", side_effect=AssertionError("Chrome must not launch")), \
                 mock.patch.object(browser_cfg, "_find_chrome", return_value=""):
                os.environ.pop("CHROME_PATH", None)
                with self.assertRaisesRegex(StopRun, "Chrome not found"):
                    browser.launch_or_attach(mock.MagicMock())


if __name__ == "__main__":
    unittest.main(verbosity=2)
