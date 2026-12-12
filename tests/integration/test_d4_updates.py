import json
import os
import struct
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core.applog import AppLogger, LogQuery  # noqa: E402
from app.core.controller import RunState, Snapshot  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.core.update_downloader import DownloadError, download_installer  # noqa: E402
from app.core.update_installer import evaluate_post_update_startup, record_pending_update  # noqa: E402
from app.core.update_manifest import ManifestValidationError, fetch_github_releases, parse_manifest  # noqa: E402
from app.core.update_service import UpdateConfig, UpdateService, UpdateState  # noqa: E402
from app.core.update_verifier import compute_sha256, verify_installer  # noqa: E402
from app.core.version_service import compare_versions, is_newer_version, is_version_below, parse_semver  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from scripts.build_helpers.generate_release_manifest import generate_release_artifacts  # noqa: E402
from tests.integration.test_d2_safe_restart import FakeController, wait_for  # noqa: E402


def _make_fake_pe_bytes(size: int = 8192) -> bytes:
    buf = bytearray(b"\x00" * max(2048, size))
    buf[0:2] = b"MZ"
    e_lfanew = 0x80
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    buf[e_lfanew : e_lfanew + 4] = b"PE\x00\x00"
    return bytes(buf)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None, drop_after: int | None = None):
        self._body = body
        self.status = status
        self.headers = headers or {}
        self._offset = 0
        self._drop_after = drop_after

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            data = self._body[self._offset:]
            self._offset = len(self._body)
            return data
        if self._drop_after is not None and self._offset >= self._drop_after:
            raise urllib.error.URLError("simulated dropped connection mid-transfer")
        end = min(len(self._body), self._offset + n)
        if self._drop_after is not None and end > self._drop_after:
            end = self._drop_after
        chunk = self._body[self._offset:end]
        self._offset = end
        return chunk


def _make_fake_urlopen(cfg: dict):
    import urllib.error

    def _fake_urlopen(req, timeout=15.0):
        req_url = req.full_url if hasattr(req, "full_url") else str(req)
        req_headers = {k.lower(): v for k, v in (req.header_items() if hasattr(req, "header_items") else [])}
        req_auth = req_headers.get("authorization", "")
        cfg["auth_headers_seen"].append(req_auth)
        if cfg.get("required_auth") and req_auth != cfg["required_auth"]:
            raise urllib.error.HTTPError(req_url, 401, "Unauthorized", {}, None)

        if req_url.endswith("/latest.json"):
            payload = cfg["manifest_bytes"]
            return _FakeHTTPResponse(payload, status=200, headers={"Content-Length": str(len(payload))})

        if req_url.endswith("/Automation-Setup.exe"):
            data = cfg["installer_bytes"]
            rng = req_headers.get("range", "")
            if cfg.get("drop_first_request") and not cfg["dropped_once"]:
                cfg["dropped_once"] = True
                half = len(data) // 2
                return _FakeHTTPResponse(
                    data,
                    status=200,
                    headers={"Content-Length": str(len(data))},
                    drop_after=half,
                )
            if rng.startswith("bytes="):
                start = int(rng.split("=", 1)[1].split("-", 1)[0] or 0)
                chunk = data[start:]
                return _FakeHTTPResponse(
                    chunk,
                    status=206,
                    headers={
                        "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}",
                        "Content-Length": str(len(chunk)),
                    },
                )
            return _FakeHTTPResponse(data, status=200, headers={"Content-Length": str(len(data))})

        raise urllib.error.HTTPError(req_url, 404, "Not Found", {}, None)

    return _fake_urlopen


class UpdateSystemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "data"
        self.updates = self.root / "updates"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "AUTOMATION_UPDATES_DIR": str(self.updates),
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.paths = Paths(self.home)
        self.paths.ensure_runtime_dirs()
        (self.home / ".env").write_text("SYSTEM_ID=SYS-01\n", encoding="utf-8")
        self.logger = AppLogger(self.paths.app_log_file, logs_dir=self.paths.logs_dir, env_path=self.paths.env_file)

    def tearDown(self):
        self._tmp.cleanup()

    def test_semver_and_manifest_validation(self):
        self.assertEqual(compare_versions("v1.0.0", "1.0.0"), 0)
        self.assertTrue(is_newer_version("1.1.0", "1.0.0"))
        self.assertFalse(is_newer_version("1.0.0", "1.0.0"))
        self.assertTrue(parse_semver("1.2.0-beta.1") < parse_semver("1.2.0"))
        self.assertTrue(is_version_below("1.0.0", "1.1.0"))

        with self.assertRaises(ManifestValidationError):
            parse_manifest("{not json")
        with self.assertRaises(ManifestValidationError):
            parse_manifest({"version": "1.1.0", "release_date": "2026-12-08", "download_url": "https://example.com/a.exe", "sha256": "0" * 64})
        with self.assertRaises(ManifestValidationError):
            parse_manifest({"version": "1.1.0", "release_date": "2026-12-08", "download_url": "http://insecure.example.com/a.exe", "sha256": "a" * 64})

        m = parse_manifest({
            "version": "1.1.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-08T12:00:00Z",
            "download_url": "https://github.com/org/repo/releases/download/v1.1.0/Automation-Setup.exe",
            "sha256": "a" * 64,
            "mandatory": True,
            "release_notes": "Fixes",
        })
        self.assertEqual(m.version, "1.1.0")
        self.assertTrue(m.mandatory)

    def test_check_download_resume_verify_auth_and_update_service(self):
        pe_bytes = _make_fake_pe_bytes(16384)
        pe_sha = compute_sha256_bytes(pe_bytes)
        manifest_obj = {
            "version": "9.9.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-09T00:00:00Z",
            "download_url": "https://github.com/example-owner/Automation/releases/download/v9.9.0/Automation-Setup.exe",
            "sha256": pe_sha,
            "mandatory": False,
            "release_notes": "Important security and feature update.",
        }
        server_cfg = {
            "manifest_bytes": json.dumps(manifest_obj).encode("utf-8"),
            "installer_bytes": pe_bytes,
            "drop_first_request": True,
            "dropped_once": False,
            "required_auth": "Bearer secret-release-token",
            "auth_headers_seen": [],
        }

        now = [100000.0]
        ctl = FakeController(self.paths)
        cfg = UpdateConfig(
            manifest_url="https://github.com/example-owner/Automation/releases/latest/download/latest.json"
        )
        svc = UpdateService(
            paths=self.paths,
            controller=ctl,
            logger=self.logger,
            config=cfg,
            auth_header_provider=lambda: {"Authorization": "Bearer secret-release-token"},
            clock=lambda: now[0],
        )

        with mock.patch("urllib.request.urlopen", side_effect=_make_fake_urlopen(server_cfg)):
            # Unauthorized request fails cleanly without token
            unauth_svc = UpdateService(paths=self.paths, controller=ctl, logger=self.logger, config=cfg)
            st_unauth = unauth_svc.check_for_updates(force=True)
            self.assertEqual(st_unauth.state, UpdateState.FAILED)

            # Check does not download installer yet
            st = svc.check_for_updates(force=True)
            self.assertEqual(st.state, UpdateState.UPDATE_AVAILABLE)
            self.assertEqual(st.latest_version, "9.9.0")
            self.assertIsNone(st.installer_path)
            self.assertFalse(svc.should_auto_check())  # within 24h cooldown
            now[0] += 86401.0
            self.assertTrue(svc.should_auto_check())

            # Download resumes after dropped connection & verifies PE + SHA-256
            prog_events = []
            st_dl = svc.download_and_verify(progress_cb=prog_events.append)
            self.assertEqual(st_dl.state, UpdateState.READY_TO_INSTALL)
            self.assertTrue(st_dl.installer_path.is_file())
            self.assertEqual(st_dl.installer_path.read_bytes(), pe_bytes)
            self.assertEqual(st_dl.download_progress, 100)
            self.assertFalse(st_dl.installer_path.resolve().is_relative_to(self.home.resolve()))
            self.assertTrue(prog_events[-1].percent == 100)
            self.assertGreaterEqual(len(server_cfg["auth_headers_seen"]), 3)

            # Token must never be logged
            for entry in self.logger.service.query(LogQuery()):
                self.assertNotIn("secret-release-token", entry.message)

            # Corrupted checksum must fail verification and refuse install
            bad_manifest = parse_manifest({**manifest_obj, "sha256": "b" * 64})
            bad_res = verify_installer(st_dl.installer_path, bad_manifest)
            self.assertFalse(bad_res.valid)
            self.assertIn("SHA-256 mismatch", bad_res.message)

            # Authenticode enforcement fails cleanly when unsigned
            sig_fail = verify_installer(
                st_dl.installer_path,
                st_dl.manifest,
                expected_publisher="CN=Automation",
                require_signature=True,
                signature_checker=lambda _p, _pub: (False, "", "NotSigned"),
            )
            self.assertFalse(sig_fail.valid)

            # Authenticode passes when valid signature & publisher match
            sig_ok = verify_installer(
                st_dl.installer_path,
                st_dl.manifest,
                expected_publisher="CN=Automation",
                require_signature=True,
                signature_checker=lambda _p, _pub: (True, "CN=Automation", "Valid"),
            )
            self.assertTrue(sig_ok.valid)

            # Insufficient disk space check rejects safely
            with self.assertRaises(DownloadError):
                download_installer(
                    manifest_obj["download_url"],
                    self.updates / "space_test",
                    headers={"Authorization": "Bearer secret-release-token"},
                    min_free_margin_bytes=999_999_999,
                    disk_usage_fn=lambda _p: type("U", (), {"free": 1024})(),
                )

            # Packaged data/updates staging works while raw data/ or data/downloads is rejected
            with self.assertRaises(DownloadError):
                download_installer(
                    manifest_obj["download_url"],
                    self.home / "downloads",
                    headers={"Authorization": "Bearer secret-release-token"},
                    data_dir=self.home,
                )
            packaged_dl = download_installer(
                manifest_obj["download_url"],
                self.home / "updates",
                filename="Automation-Setup-9.9.0.exe",
                headers={"Authorization": "Bearer secret-release-token"},
                data_dir=self.home,
            )
            self.assertTrue(packaged_dl.is_file())

    def test_safe_install_worker_handling_post_update_verification_and_data_preservation(self):
        pe_bytes = _make_fake_pe_bytes(8192)
        pe_path = self.updates / "Automation-Setup-9.9.0.exe"
        self.updates.mkdir(parents=True, exist_ok=True)
        pe_path.write_bytes(pe_bytes)
        (self.home / "worklist.xlsx").write_text("user-worklist", encoding="utf-8")
        (self.home / "THANA_NO.xlsx").write_text("user-thana", encoding="utf-8")
        (self.home / "downloads" / "d1").mkdir(parents=True, exist_ok=True)
        (self.home / "downloads" / "d1" / "file.pdf").write_bytes(b"%PDF")

        manifest = parse_manifest({
            "version": "9.9.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-09T00:00:00Z",
            "download_url": "https://github.com/org/repo/releases/download/v9.9.0/Automation-Setup.exe",
            "sha256": compute_sha256(pe_path),
            "mandatory": False,
            "release_notes": "Notes",
        })
        ctl = FakeController(self.paths)
        svc = UpdateService(
            paths=self.paths,
            controller=ctl,
            logger=self.logger,
            config=UpdateConfig(manifest_url="https://github.com/org/repo/releases/latest/download/latest.json"),
        )
        with svc._lock:
            svc._status.manifest = manifest
            svc._status.latest_version = manifest.version
            svc._status.installer_path = pe_path
            svc._status.state = UpdateState.READY_TO_INSTALL

        # 1. Manual submission pending -> postpones safely without force-killing
        ctl.state = RunState.WAITING_MANUAL
        st_manual = svc.install_and_restart(wait_timeout_s=1.0)
        self.assertEqual(st_manual.state, UpdateState.READY_TO_INSTALL)
        self.assertIn("manual", st_manual.error_message.lower())

        # 2. Worker refuses to stop -> graceful stop requested, postpones without force-kill
        ctl.state = RunState.RUNNING
        ctl.request_stop = mock.MagicMock()
        st_timeout = svc.install_and_restart(wait_timeout_s=0.3)
        ctl.request_stop.assert_called_once()
        self.assertEqual(st_timeout.state, UpdateState.READY_TO_INSTALL)
        self.assertIn("postponed", st_timeout.error_message.lower())

        # 3. Worker stops cleanly -> writes apply_update.cmd, records pending_update, launches helper, preserves data/
        ctl.state = RunState.STOPPED
        launched_scripts = []
        closed = []
        st_go = svc.install_and_restart(
            on_request_app_close=lambda: closed.append(True),
            launcher=lambda s: launched_scripts.append(s),
            target_exe=Path(r"C:\Fake\Automation.exe"),
            install_dir=Path(r"C:\Fake"),
        )
        self.assertEqual(st_go.state, UpdateState.RESTARTING)
        self.assertEqual(closed, [True])
        self.assertEqual(len(launched_scripts), 1)
        cmd_text = launched_scripts[0].read_text(encoding="utf-8")
        self.assertIn("/SILENT /CLOSEAPPLICATIONS", cmd_text)
        self.assertIn("/FORCECLOSEAPPLICATIONS /NORESTART", cmd_text)
        self.assertIn('start /wait "" %INSTALLER%', cmd_text)
        self.assertIn("ping -n 2 127.0.0.1", cmd_text)
        self.assertTrue((self.updates / "pending_update.json").is_file())
        self.assertTrue((self.home / "worklist.xlsx").is_file())
        self.assertTrue((self.home / "downloads" / "d1" / "file.pdf").is_file())

        # 4. Post-update startup evaluation preserves installer on failure and deletes new .exe on success
        (self.updates / "last_install_exit_code.txt").write_text("1", encoding="utf-8")
        fail_outcome = evaluate_post_update_startup("1.0.0", self.updates, logger=self.logger, system_id="SYS-01")
        self.assertTrue(fail_outcome.had_pending)
        self.assertFalse(fail_outcome.succeeded)
        self.assertTrue(pe_path.is_file())

        # Success case deletes the newly installed setup .exe cleanly while leaving data/ intact
        from app.core.update_installer import default_script_launcher, record_pending_update
        record_pending_update(self.updates, "1.0.0", "9.9.0", pe_path, system_id="SYS-01")
        (self.updates / "last_install_exit_code.txt").write_text("0", encoding="utf-8")
        ok_outcome = evaluate_post_update_startup("9.9.0", self.updates, logger=self.logger, system_id="SYS-01")
        self.assertTrue(ok_outcome.had_pending)
        self.assertTrue(ok_outcome.succeeded)
        self.assertFalse(pe_path.exists())
        self.assertTrue((self.home / "worklist.xlsx").is_file())

        # default_script_launcher never combines CREATE_NO_WINDOW with DETACHED_PROCESS
        with mock.patch("app.core.update_installer.subprocess.Popen") as popen_mock:
            default_script_launcher(launched_scripts[0])
        popen_mock.assert_called_once()
        cflags = popen_mock.call_args.kwargs.get("creationflags", 0)
        self.assertFalse(cflags & getattr(__import__("subprocess"), "DETACHED_PROCESS", 0))

    def test_release_manifest_generator_and_ui_updates_tab(self):
        fake_setup = self.root / "release_out" / "Automation-Setup.exe"
        fake_setup.parent.mkdir(parents=True)
        fake_setup.write_bytes(_make_fake_pe_bytes(4096))
        disk_ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

        m_path, s_path, c_path = generate_release_artifacts(
            version=disk_ver,
            installer_path=fake_setup,
            repo="example-owner/Automation",
            output_dir=fake_setup.parent,
            verify_version_file=True,
        )
        parsed = parse_manifest(m_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed.version, disk_ver)
        self.assertEqual(parsed.sha256, compute_sha256(fake_setup))
        self.assertTrue(s_path.is_file())
        self.assertTrue(c_path.is_file())

        # UI test: Update Available triggers Dashboard banner + Updates tab button visibility
        manifest_up = parse_manifest({
            "version": "9.9.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-09T00:00:00Z",
            "download_url": "https://github.com/example-owner/Automation/releases/download/v9.9.0/Automation-Setup.exe",
            "sha256": compute_sha256(fake_setup),
            "mandatory": False,
            "release_notes": "UI release notes text",
        })
        ctl = FakeController(self.paths)
        usvc = UpdateService(
            paths=self.paths,
            controller=ctl,
            logger=self.logger,
            config=UpdateConfig(
                manifest_url="https://github.com/example-owner/Automation/releases/latest/download/latest.json",
                auto_check=False,
            ),
            manifest_fetcher=lambda _u, headers=None: manifest_up,
        )
        win = MainWindow(ctl=ctl, update_service=usvc)
        try:
            win.updates_tab.check_updates_async(force=True)
            self.assertTrue(
                wait_for(lambda: (self.app.processEvents(), not win.updates_tab._busy)[1], timeout=4.0)
            )
            self.app.processEvents()
            self.assertEqual(win.updates_tab.fields["status"].text(), "Update Available")
            self.assertEqual(win.updates_tab.fields["latest"].text(), "9.9.0")
            self.assertTrue(win.updates_tab.btn_download.isVisibleTo(win.updates_tab))
            self.assertFalse(win.updates_tab.btn_restart_update.isVisibleTo(win.updates_tab))
            self.assertIn("9.9.0", win.dashboard.update_banner_lbl.text())
        finally:
            win.timer.stop()
            win.files_tab.shutdown()
            win.updates_tab.shutdown()
            win.safe_restart.shutdown()
            win.close()
            self.app.processEvents()

    def test_multi_version_selection_rollback_and_delete_newer_updates(self):
        pe_new = _make_fake_pe_bytes(16384)
        pe_prev = _make_fake_pe_bytes(12288)
        pe_old = _make_fake_pe_bytes(10240)
        sha_new = compute_sha256_bytes(pe_new)
        sha_prev = compute_sha256_bytes(pe_prev)
        sha_old = compute_sha256_bytes(pe_old)

        # Installed version in repo VERSION is currently >= 1.0.1 (e.g. 1.0.1)
        m_latest = {
            "version": "2.0.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-10T10:00:00Z",
            "download_url": "https://github.com/example-owner/Automation/releases/download/v2.0.0/Automation-Setup.exe",
            "sha256": sha_new,
            "mandatory": False,
            "release_notes": "Release 2.0.0",
        }
        m_mid = {
            "version": "1.5.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-09T10:00:00Z",
            "download_url": "https://github.com/example-owner/Automation/releases/download/v1.5.0/Automation-Setup.exe",
            "sha256": sha_new,
            "mandatory": False,
            "release_notes": "Release 1.5.0",
        }
        releases_json = json.dumps([
            {
                "tag_name": "v2.0.0",
                "draft": False,
                "published_at": "2026-12-10T10:00:00Z",
                "body": "Release 2.0.0",
                "assets": [
                    {"name": "latest.json", "browser_download_url": "https://github.com/example-owner/Automation/releases/download/v2.0.0/latest.json"},
                    {"name": "Automation-Setup.exe", "browser_download_url": m_latest["download_url"], "digest": f"sha256:{sha_new}"},
                ],
            },
            {
                "tag_name": "v1.5.0",
                "draft": False,
                "published_at": "2026-12-09T10:00:00Z",
                "body": "Release 1.5.0",
                "assets": [
                    {"name": "Automation-Setup.exe", "browser_download_url": m_mid["download_url"], "digest": f"sha256:{sha_new}"},
                ],
            },
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "published_at": "2026-12-07T10:00:00Z",
                "body": "Initial v1.0.0",
                "assets": [
                    {"name": "Automation-Setup.exe", "browser_download_url": "https://github.com/example-owner/Automation/releases/download/v1.0.0/Automation-Setup.exe", "digest": f"sha256:{sha_prev}"},
                ],
            },
            {
                "tag_name": "v0.9.0",
                "draft": False,
                "published_at": "2026-12-01T10:00:00Z",
                "body": "Older v0.9.0",
                "assets": [
                    {"name": "Automation-Setup.exe", "browser_download_url": "https://github.com/example-owner/Automation/releases/download/v0.9.0/Automation-Setup.exe"},
                    {"name": "SHA256SUMS.txt", "browser_download_url": "https://github.com/example-owner/Automation/releases/download/v0.9.0/SHA256SUMS.txt"},
                ],
            },
        ]).encode("utf-8")

        def fake_urlopen(req, timeout=15.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.github.com/repos/example-owner/Automation/releases" in url:
                return _FakeHTTPResponse(releases_json, headers={"Content-Length": str(len(releases_json))})
            if url.endswith("/releases/latest/download/latest.json") or url.endswith("/v2.0.0/latest.json"):
                b = json.dumps(m_latest).encode("utf-8")
                return _FakeHTTPResponse(b, headers={"Content-Length": str(len(b))})
            if url.endswith("/v0.9.0/SHA256SUMS.txt"):
                b = f"{sha_old}  Automation-Setup.exe\n".encode("utf-8")
                return _FakeHTTPResponse(b, headers={"Content-Length": str(len(b))})
            if url.endswith("/v2.0.0/Automation-Setup.exe") or url.endswith("/v1.5.0/Automation-Setup.exe"):
                return _FakeHTTPResponse(pe_new, headers={"Content-Length": str(len(pe_new))})
            if url.endswith("/v1.0.0/Automation-Setup.exe"):
                return _FakeHTTPResponse(pe_prev, headers={"Content-Length": str(len(pe_prev))})
            if url.endswith("/v0.9.0/Automation-Setup.exe"):
                return _FakeHTTPResponse(pe_old, headers={"Content-Length": str(len(pe_old))})
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        # Pre-seed a newer cached update installer and partial file, plus important user data
        (self.home / "worklist.xlsx").write_bytes(b"USER_WORKLIST_KEEP")
        self.updates.mkdir(parents=True, exist_ok=True)
        newer_cached = self.updates / "Automation-Setup-2.0.0.exe"
        newer_cached.write_bytes(pe_new)
        newer_part = self.updates / "Automation-Setup-2.1.0.exe.part"
        newer_part.write_bytes(b"partial")

        ctl = FakeController(self.paths)
        cfg = UpdateConfig(repository="example-owner/Automation", auto_check=False)
        svc = UpdateService(paths=self.paths, controller=ctl, logger=self.logger, config=cfg)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            rels = fetch_github_releases("example-owner/Automation")
            self.assertEqual([r.version for r in rels], ["2.0.0", "1.5.0", "1.0.0", "0.9.0"])

            st = svc.check_for_updates(force=True)
            # Default update is newest (2.0.0), and cached 2.0.0 verifies cleanly as READY_TO_INSTALL
            self.assertEqual(st.selected_version, "2.0.0")
            self.assertEqual(st.upgrade_versions, ["2.0.0", "1.5.0"])
            # Default rollback is previous older release (1.0.0), older (0.9.0) also listed
            self.assertEqual(st.rollback_versions, ["1.0.0", "0.9.0"])
            self.assertEqual(st.selected_rollback_version, "1.0.0")

            # Selecting a non-newest upgrade version (1.5.0) works cleanly
            st_mid = svc.select_target_version("1.5.0")
            self.assertEqual(st_mid.selected_version, "1.5.0")
            self.assertEqual(st_mid.latest_version, "1.5.0")
            self.assertEqual(st_mid.state, UpdateState.UPDATE_AVAILABLE)

            # UI reflects both dropdowns with defaults and no vertical label clipping
            win = MainWindow(ctl=ctl, update_service=svc)
            try:
                win.resize(1280, 720)
                win.show()
                self.app.processEvents()
                self.assertEqual(win.updates_tab.cmb_target_version.currentData(), "1.5.0")
                self.assertEqual(win.updates_tab.cmb_rollback_version.currentData(), "1.0.0")
                self.assertTrue(win.updates_tab.btn_rollback.isEnabled())
                self.assertEqual(win.updates_tab.btn_rollback.text(), "Rollback and Restart")
                for lbl in win.updates_tab.fields.values():
                    self.assertGreaterEqual(lbl.height(), 18)
            finally:
                win.timer.stop()
                win.files_tab.shutdown()
                win.updates_tab.shutdown()
                win.safe_restart.shutdown()
                win.close()
                self.app.processEvents()

            # Rollback to default previous version (1.0.0) & delete newer cached updates
            launched_scripts: list[Path] = []
            closed = [False]
            rb_st = svc.rollback_and_restart(
                delete_newer=True,
                on_request_app_close=lambda: closed.__setitem__(0, True),
                launcher=launched_scripts.append,
                target_exe=self.root / "app" / "Automation.exe",
                install_dir=self.root / "app",
            )
            self.assertEqual(rb_st.state, UpdateState.RESTARTING)
            self.assertTrue(closed[0])
            self.assertEqual(len(launched_scripts), 1)
            self.assertTrue((self.updates / "Automation-Setup-1.0.0.exe").is_file())
            self.assertFalse(newer_cached.exists())
            self.assertFalse(newer_part.exists())
            self.assertEqual((self.home / "worklist.xlsx").read_bytes(), b"USER_WORKLIST_KEEP")
            self.assertEqual((self.home / ".env").read_text(encoding="utf-8"), "SYSTEM_ID=SYS-01\n")

        # Post-rollback startup evaluation distinguishes failed unchanged version vs succeeded rollback
        (self.updates / "last_install_exit_code.txt").write_text("0", encoding="utf-8")
        fail_rb = evaluate_post_update_startup("1.0.1", self.updates, logger=self.logger, system_id="SYS-01")
        self.assertTrue(fail_rb.had_pending)
        self.assertFalse(fail_rb.succeeded)

        record_pending_update(self.updates, "1.0.1", "1.0.0", self.updates / "Automation-Setup-1.0.0.exe", action="rollback")
        (self.updates / "last_install_exit_code.txt").write_text("0", encoding="utf-8")
        ok_rb = evaluate_post_update_startup("1.0.0", self.updates, logger=self.logger, system_id="SYS-01")
        self.assertTrue(ok_rb.had_pending)
        self.assertTrue(ok_rb.succeeded)
        self.assertIn("rolled back", ok_rb.message.lower())

    def test_https_update_requests_pass_verified_certifi_ssl_context(self):
        import ssl
        import urllib.request
        from app.core.update_manifest import build_ssl_context, open_url

        ctx = build_ssl_context()
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 50)

        captured_contexts = []

        def fake_urlopen(req, timeout=15.0, context=None):
            captured_contexts.append(context)
            return mock.MagicMock()

        req = urllib.request.Request("https://github.com/example/releases/latest/download/latest.json")
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            open_url(req, timeout_s=10.0)
        self.assertEqual(len(captured_contexts), 1)
        self.assertIsInstance(captured_contexts[0], ssl.SSLContext)
        self.assertEqual(captured_contexts[0].verify_mode, ssl.CERT_REQUIRED)

    def test_releases_atom_fallback_persisted_catalog_and_import_rollback_installer(self):
        from app.core.version_service import VersionInfo

        def _make_versioned_pe(major: int, minor: int, patch: int, size: int = 8192) -> bytes:
            buf = bytearray(_make_fake_pe_bytes(size))
            ms = (major << 16) | minor
            ls = patch << 16
            struct.pack_into("<6I", buf, 1024, 0xFEEF04BD, 0x00010000, ms, ls, ms, ls)
            return bytes(buf)

        pe_200 = _make_versioned_pe(2, 0, 0)
        pe_102 = _make_versioned_pe(1, 0, 2)
        pe_101 = _make_versioned_pe(1, 0, 1)
        sha_200 = compute_sha256_bytes(pe_200)
        sha_102 = compute_sha256_bytes(pe_102)
        sha_101 = compute_sha256_bytes(pe_101)

        m_200 = {
            "version": "2.0.0",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-11T00:00:00Z",
            "download_url": "https://github.com/example-owner/Automation/releases/download/v2.0.0/Automation-Setup.exe",
            "sha256": sha_200,
            "mandatory": False,
            "release_notes": "Release 2.0.0",
        }
        m_102 = {
            "version": "1.0.2",
            "minimum_supported_version": "1.0.0",
            "release_date": "2026-12-10T00:00:00Z",
            "download_url": "https://github.com/example-owner/Automation/releases/download/v1.0.2/Automation-Setup.exe",
            "sha256": sha_102,
            "mandatory": False,
            "release_notes": "Release 1.0.2",
        }
        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Release notes from Automation</title>
  <entry>
    <id>tag:github.com,2008:Repository/1/v2.0.0</id>
    <updated>2026-12-11T00:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/example-owner/Automation/releases/tag/v2.0.0"/>
    <title>v2.0.0</title>
  </entry>
  <entry>
    <id>tag:github.com,2008:Repository/1/v1.0.2</id>
    <updated>2026-12-10T00:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/example-owner/Automation/releases/tag/v1.0.2"/>
    <title>v1.0.2</title>
  </entry>
  <entry>
    <id>tag:github.com,2008:Repository/1/v1.0.1</id>
    <updated>2026-12-09T00:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/example-owner/Automation/releases/tag/v1.0.1"/>
    <title>v1.0.1</title>
  </entry>
</feed>"""

        def fake_urlopen(req, timeout=15.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "api.github.com/repos/example-owner/Automation/releases" in url:
                raise urllib.error.HTTPError(url, 403, "API rate limit exceeded", {}, None)
            if url.endswith("/releases.atom"):
                return _FakeHTTPResponse(atom_xml, headers={"Content-Length": str(len(atom_xml))})
            if url.endswith("/releases/latest/download/latest.json") or url.endswith("/v2.0.0/latest.json"):
                b = json.dumps(m_200).encode("utf-8")
                return _FakeHTTPResponse(b, headers={"Content-Length": str(len(b))})
            if url.endswith("/v1.0.2/latest.json"):
                b = json.dumps(m_102).encode("utf-8")
                return _FakeHTTPResponse(b, headers={"Content-Length": str(len(b))})
            if url.endswith("/v1.0.1/SHA256SUMS.txt"):
                b = f"{sha_101}  Automation-Setup.exe\n".encode("utf-8")
                return _FakeHTTPResponse(b, headers={"Content-Length": str(len(b))})
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        now = [200000.0]
        ctl = FakeController(self.paths)
        cfg = UpdateConfig(repository="example-owner/Automation", auto_check=True)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            rels = fetch_github_releases("example-owner/Automation")
            self.assertEqual([r.version for r in rels], ["2.0.0", "1.0.2", "1.0.1"])

            with mock.patch(
                "app.core.update_service.load_version_info",
                return_value=VersionInfo(
                    app_name="Automation",
                    version="1.0.3",
                    build_number="1",
                    data_schema_version=1,
                    install_dir=self.root,
                    data_dir=self.home,
                ),
            ):
                svc_103 = UpdateService(paths=self.paths, controller=ctl, logger=self.logger, config=cfg, clock=lambda: now[0])
                st_103 = svc_103.check_for_updates(force=True)
                self.assertEqual(st_103.rollback_versions, ["1.0.2", "1.0.1"])
                self.assertFalse(svc_103.should_auto_check())

            # Upgrade to v2.0.0 within the 24h window: persisted releases show rollback immediately AND triggers refresh once
            with mock.patch(
                "app.core.update_service.load_version_info",
                return_value=VersionInfo(
                    app_name="Automation",
                    version="2.0.0",
                    build_number="1",
                    data_schema_version=1,
                    install_dir=self.root,
                    data_dir=self.home,
                ),
            ):
                svc_200 = UpdateService(paths=self.paths, controller=ctl, logger=self.logger, config=cfg, clock=lambda: now[0] + 60.0)
                st_boot = svc_200.status()
                self.assertEqual(st_boot.rollback_versions, ["1.0.2", "1.0.1"])
                self.assertTrue(svc_200.should_auto_check())
                st_after = svc_200.check_for_updates(force=False)
                self.assertFalse(svc_200.should_auto_check())
                self.assertEqual(st_after.rollback_versions, ["1.0.2", "1.0.1"])

                # Importing an artifact installer named generically 'Automation-Setup.exe' extracts 1.0.2 from PE metadata
                artifact_exe = self.root / "actions_artifact" / "Automation-Setup.exe"
                artifact_exe.parent.mkdir(parents=True, exist_ok=True)
                artifact_exe.write_bytes(pe_102)
                ver, cached_dest, st_imp = svc_200.import_local_rollback_installer(artifact_exe)
                self.assertEqual(ver, "1.0.2")
                self.assertTrue(cached_dest.is_file())
                self.assertEqual(cached_dest.name, "Automation-Setup-1.0.2.exe")
                self.assertIn("1.0.2", st_imp.local_rollback_versions)
                self.assertEqual(st_imp.selected_rollback_version, "1.0.2")

                # Reject importing same/newer version and invalid executable
                same_exe = self.root / "actions_artifact" / "Automation-Setup-2.0.0.exe"
                same_exe.write_bytes(pe_200)
                with self.assertRaises(ValueError):
                    svc_200.import_local_rollback_installer(same_exe)

                bad_exe = self.root / "actions_artifact" / "bad.exe"
                bad_exe.write_bytes(b"NOT_A_PE")
                with self.assertRaises(ValueError):
                    svc_200.import_local_rollback_installer(bad_exe)


def compute_sha256_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest().lower()


if __name__ == "__main__":
    unittest.main(verbosity=2)
