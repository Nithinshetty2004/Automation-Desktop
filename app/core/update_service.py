from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

from .applog import AppLogger
from .paths import Paths, app_root, exe_path, is_frozen
from .update_downloader import DownloadCancelledError, DownloadProgress, download_installer
from .update_installer import (
    PostUpdateOutcome,
    delete_newer_installers,
    evaluate_post_update_startup,
    import_rollback_installer,
    list_local_rollback_installers,
    list_newer_cached_installers,
    prepare_and_launch_update,
)
from .update_manifest import UpdateManifest, fetch_github_releases, fetch_manifest, parse_manifest, sanitize_url_for_log
from .update_verifier import VerificationResult, check_authenticode_signature, is_valid_pe_executable, verify_installer
from .version_service import compare_versions, is_newer_version, is_version_below, load_version_info, parse_semver


class UpdateState(str, Enum):
    CHECKING = "Checking"
    UP_TO_DATE = "Up to Date"
    UPDATE_AVAILABLE = "Update Available"
    DOWNLOADING = "Downloading"
    DOWNLOAD_COMPLETE = "Download Complete"
    VERIFYING = "Verifying"
    READY_TO_INSTALL = "Ready to Install"
    WAITING_FOR_WORKER = "Waiting for Worker"
    INSTALLING = "Installing"
    RESTARTING = "Restarting"
    FAILED = "Failed"
    UPDATE_REQUIRED = "Update Required"


@dataclass(frozen=True)
class UpdateConfig:
    repository: str = ""
    manifest_url: str = ""
    expected_publisher: str = ""
    require_signature: bool = False
    auto_check: bool = True
    check_interval_hours: float = 24.0

    @property
    def configured_manifest_url(self) -> str:
        url = (self.manifest_url or "").strip()
        if url:
            return url
        repo = (self.repository or "").strip().strip("/")
        if repo and "/" in repo:
            return f"https://github.com/{repo}/releases/latest/download/latest.json"
        return ""

    @property
    def is_configured(self) -> bool:
        return bool(self.configured_manifest_url)


@dataclass
class UpdateStatus:
    state: UpdateState = UpdateState.UP_TO_DATE
    installed_version: str = "1.0.0"
    latest_version: str = ""
    release_date: str = ""
    release_notes: str = ""
    download_progress: int = 0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    installer_size_bytes: int = 0
    verification_status: str = "Not verified yet"
    last_check_time: str = "-"
    last_check_epoch: float = 0.0
    last_result: str = "Not checked yet"
    error_message: str = ""
    mandatory: bool = False
    auto_check_enabled: bool = True
    config_configured: bool = False
    installer_path: Path | None = None
    manifest: UpdateManifest | None = None
    available_releases: list[UpdateManifest] = field(default_factory=list)
    upgrade_versions: list[str] = field(default_factory=list)
    rollback_versions: list[str] = field(default_factory=list)
    local_rollback_versions: list[str] = field(default_factory=list)
    selected_version: str = ""
    selected_rollback_version: str = ""
    releases_history_warning: str = ""


def load_update_config(config_path: Path | None = None) -> UpdateConfig:
    if config_path and Path(config_path).is_file():
        try:
            raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return UpdateConfig(
                    repository=str(raw.get("repository") or ""),
                    manifest_url=str(raw.get("manifest_url") or ""),
                    expected_publisher=str(raw.get("expected_publisher") or ""),
                    require_signature=bool(raw.get("require_signature", False)),
                    auto_check=bool(raw.get("auto_check", True)),
                    check_interval_hours=float(raw.get("check_interval_hours", 24.0)),
                )
        except (OSError, ValueError):
            pass
    return UpdateConfig()


class UpdateService:
    """Centralized, UI-independent manager for checking, downloading, verifying, and installing updates."""

    def __init__(
        self,
        paths: Paths | None = None,
        controller=None,
        logger: AppLogger | None = None,
        config: UpdateConfig | None = None,
        manifest_fetcher: Callable[..., UpdateManifest] | None = None,
        downloader: Callable[..., Path] | None = None,
        verifier: Callable[..., VerificationResult] | None = None,
        signature_checker: Callable[[Path, str], tuple[bool, str, str]] | None = None,
        auth_header_provider: Callable[[], dict[str, str]] | None = None,
        releases_fetcher: Callable[..., list[UpdateManifest]] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.paths = paths or Paths()
        self.ctl = controller
        self.logger = logger
        self.updates_dir = self.paths.updates_dir
        self._config = config if config is not None else load_update_config(self.paths.update_config_path)
        self._manifest_fetcher = manifest_fetcher or fetch_manifest
        self._releases_fetcher = releases_fetcher
        self._downloader = downloader or download_installer
        self._verifier = verifier or verify_installer
        self._signature_checker = signature_checker
        self._auth_header_provider = auth_header_provider
        self._clock = clock
        self._lock = threading.RLock()
        self._cancel_download = False
        self._last_checked_installed_version = ""

        installed = load_version_info(home=self.paths.home).version
        self._status = UpdateStatus(
            state=UpdateState.UP_TO_DATE,
            installed_version=installed,
            auto_check_enabled=self._config.auto_check,
            config_configured=self._config.is_configured,
        )
        self._load_persisted_state()
        self._refresh_rollback_catalog_locked()
        self.post_update_outcome: PostUpdateOutcome = evaluate_post_update_startup(
            installed,
            self.updates_dir,
            logger=self.logger,
            system_id=self._system_id(),
        )
        if self.post_update_outcome.had_pending:
            self._status.last_result = self.post_update_outcome.message
            if self.post_update_outcome.succeeded:
                self._refresh_rollback_catalog_locked()
            else:
                self._status.state = UpdateState.FAILED
                self._status.error_message = self.post_update_outcome.message
            self._save_persisted_state()

    def _state_file(self) -> Path:
        return self.updates_dir / "update_state.json"

    def _system_id(self) -> str:
        try:
            return self.paths.system_id
        except Exception:
            return ""

    def _log(self, level: str, msg: str, step: str, target_version: str = "") -> None:
        if not self.logger:
            return
        self.logger.log(
            msg,
            level=level,
            category="system",
            system_id=self._system_id() or None,
            step=step,
            extra={
                "installed_version": self._status.installed_version,
                "target_version": target_version or self._status.latest_version,
            },
        )

    def _load_persisted_state(self) -> None:
        sf = self._state_file()
        if not sf.is_file():
            return
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if isinstance(data.get("last_check_epoch"), (int, float)):
            self._status.last_check_epoch = float(data["last_check_epoch"])
        if data.get("last_check_time"):
            self._status.last_check_time = str(data["last_check_time"])
        if data.get("last_result"):
            self._status.last_result = str(data["last_result"])
        if "auto_check_enabled" in data:
            self._status.auto_check_enabled = bool(data["auto_check_enabled"])
        if data.get("last_checked_installed_version"):
            self._last_checked_installed_version = str(data["last_checked_installed_version"])
        if data.get("releases_history_warning"):
            self._status.releases_history_warning = str(data["releases_history_warning"])

        raw_releases = data.get("available_releases")
        if isinstance(raw_releases, list) and raw_releases:
            restored: list[UpdateManifest] = []
            for item in raw_releases:
                if not isinstance(item, dict):
                    continue
                try:
                    restored.append(parse_manifest(item, allow_local_http=True))
                except Exception:
                    continue
            if restored:
                restored.sort(key=lambda m: parse_semver(m.version), reverse=True)
                self._status.available_releases = restored
                installed = self._status.installed_version
                self._status.upgrade_versions = [
                    m.version for m in restored if is_newer_version(m.version, installed)
                ]
                saved_last_result = self._status.last_result
                self._apply_selected_manifest_locked(restored[0])
                if saved_last_result and saved_last_result != "Not checked yet":
                    self._status.last_result = saved_last_result

    def _save_persisted_state(self) -> None:
        try:
            self.updates_dir.mkdir(parents=True, exist_ok=True)
            sf = self._state_file()
            payload = {
                "last_check_epoch": self._status.last_check_epoch,
                "last_check_time": self._status.last_check_time,
                "last_result": self._status.last_result,
                "auto_check_enabled": self._status.auto_check_enabled,
                "last_checked_installed_version": self._last_checked_installed_version,
                "releases_history_warning": self._status.releases_history_warning,
                "available_releases": [
                    {
                        "version": m.version,
                        "minimum_supported_version": m.minimum_supported_version,
                        "release_date": m.release_date,
                        "download_url": m.download_url,
                        "sha256": m.sha256,
                        "mandatory": m.mandatory,
                        "release_notes": m.release_notes,
                    }
                    for m in self._status.available_releases
                ],
            }
            tmp = sf.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, sf)
        except OSError:
            pass

    def status(self) -> UpdateStatus:
        with self._lock:
            snap = dict(self._status.__dict__)
            snap["available_releases"] = list(self._status.available_releases)
            snap["upgrade_versions"] = list(self._status.upgrade_versions)
            snap["rollback_versions"] = list(self._status.rollback_versions)
            snap["local_rollback_versions"] = list(self._status.local_rollback_versions)
            return UpdateStatus(**snap)

    def _refresh_rollback_catalog_locked(self) -> None:
        installed = self._status.installed_version
        local_pairs = list_local_rollback_installers(self.updates_dir, installed)
        local_vers = [ver for ver, _ in local_pairs]
        remote_older = [
            m.version
            for m in self._status.available_releases
            if compare_versions(m.version, installed) < 0
        ]
        merged: list[str] = []
        seen: set[str] = set()
        for v in [*remote_older, *local_vers]:
            if v not in seen:
                seen.add(v)
                merged.append(v)
        merged.sort(key=parse_semver, reverse=True)
        self._status.local_rollback_versions = local_vers
        self._status.rollback_versions = merged
        if self._status.selected_rollback_version not in merged:
            self._status.selected_rollback_version = merged[0] if merged else ""

    def _cached_installer_for(self, version: str) -> Path | None:
        for directory in (self.updates_dir, self.updates_dir / "previous"):
            cand = directory / f"Automation-Setup-{version}.exe"
            if cand.is_file():
                return cand
        return None

    def _apply_selected_manifest_locked(self, manifest: UpdateManifest) -> None:
        installed = self._status.installed_version
        self._status.manifest = manifest
        self._status.selected_version = manifest.version
        self._status.latest_version = manifest.version
        self._status.release_date = manifest.release_date
        self._status.release_notes = manifest.release_notes
        self._status.mandatory = manifest.mandatory

        below_min = is_version_below(installed, manifest.minimum_supported_version)
        has_newer = is_newer_version(manifest.version, installed)
        is_older = compare_versions(manifest.version, installed) < 0

        cached = self._cached_installer_for(manifest.version)
        if cached is not None:
            ver_res = self._verifier(
                cached,
                manifest,
                expected_publisher=self._config.expected_publisher,
                require_signature=self._config.require_signature,
                signature_checker=self._signature_checker,
            )
            if ver_res.valid:
                self._status.installer_path = cached
                self._status.installer_size_bytes = ver_res.size_bytes
                self._status.verification_status = ver_res.message
                self._status.state = UpdateState.READY_TO_INSTALL
                self._status.last_result = f"Ready to install {manifest.version}"
                return

        self._status.installer_path = None
        self._status.installer_size_bytes = 0
        self._status.download_progress = 0
        self._status.verification_status = "Not verified yet"
        if has_newer and (manifest.mandatory or below_min):
            self._status.state = UpdateState.UPDATE_REQUIRED
            self._status.last_result = f"Mandatory update available: {manifest.version}"
        elif has_newer:
            self._status.state = UpdateState.UPDATE_AVAILABLE
            self._status.last_result = f"Update available: {manifest.version}"
        elif is_older:
            self._status.state = UpdateState.UPDATE_AVAILABLE
            self._status.last_result = f"Selected version {manifest.version} (older than {installed})"
        else:
            self._status.state = UpdateState.UP_TO_DATE
            self._status.last_result = f"Up to date ({installed})"

    def set_auto_check(self, enabled: bool) -> None:
        with self._lock:
            self._status.auto_check_enabled = bool(enabled)
            self._save_persisted_state()

    def should_auto_check(self) -> bool:
        with self._lock:
            if not self._status.auto_check_enabled or not self._config.is_configured:
                return False
            if self._status.last_check_epoch > 0.0 and (
                not self._last_checked_installed_version
                or self._last_checked_installed_version != self._status.installed_version
                or (bool((self._config.repository or "").strip()) and not self._status.available_releases)
            ):
                return True
            interval_s = max(60.0, float(self._config.check_interval_hours) * 3600.0)
            return (self._clock() - self._status.last_check_epoch) >= interval_s

    @staticmethod
    def _is_http_404(exc: Exception | None) -> bool:
        if exc is None:
            return False
        code = getattr(exc, "code", None)
        return code == 404 or "404" in str(exc)

    def _auth_headers(self) -> dict[str, str]:
        if not self._auth_header_provider:
            return {}
        try:
            hdrs = self._auth_header_provider() or {}
            return {str(k): str(v) for k, v in hdrs.items()}
        except Exception:
            return {}

    def check_for_updates(self, force: bool = True) -> UpdateStatus:
        manifest_url = self._config.configured_manifest_url
        with self._lock:
            if not manifest_url:
                self._status.config_configured = False
                self._status.last_result = "Update source is not configured in config/update_config.json."
                self._status.error_message = ""
                return self.status()
            if not force and not self.should_auto_check():
                return self.status()

            self._status.config_configured = True
            self._status.state = UpdateState.CHECKING
            self._status.error_message = ""

        manifest: UpdateManifest | None = None
        manifest_exc: Exception | None = None
        try:
            manifest = self._manifest_fetcher(manifest_url, headers=self._auth_headers())
        except Exception as exc:
            manifest_exc = exc

        extra_releases: list[UpdateManifest] = []
        releases_warning = ""
        fetcher = self._releases_fetcher
        if fetcher is None and (self._config.repository or "").strip():
            fetcher = fetch_github_releases
        if fetcher is not None and (manifest is not None or self._is_http_404(manifest_exc)):
            try:
                extra_releases = fetcher(
                    self._config.repository,
                    headers=self._auth_headers(),
                ) or []
            except Exception as exc:
                extra_releases = []
                releases_warning = f"Older release list unavailable ({exc})."
                self._log(
                    "WARNING",
                    f"Release history lookup failed ({self._config.repository}): {exc}",
                    step="UpdateCheck",
                )

        if manifest is None and extra_releases:
            manifest = extra_releases[0]
            manifest_exc = None

        if manifest is None:
            err_msg = (
                "No published release manifest (latest.json) found on GitHub yet. "
                "Publish a release via GitHub Actions first."
                if self._is_http_404(manifest_exc)
                else f"Update check failed: {manifest_exc}"
            )
            with self._lock:
                now = self._clock()
                self._status.last_check_epoch = now
                self._status.last_check_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
                self._status.state = UpdateState.FAILED
                self._status.error_message = err_msg
                self._status.last_result = err_msg
                self._status.releases_history_warning = releases_warning
                self._last_checked_installed_version = self._status.installed_version
                self._refresh_rollback_catalog_locked()
                self._save_persisted_state()
            self._log(
                "WARNING",
                f"Update check failed ({sanitize_url_for_log(manifest_url)}): {manifest_exc}",
                step="UpdateCheck",
            )
            return self.status()

        by_ver: dict[str, UpdateManifest] = {manifest.version: manifest}
        for rel in extra_releases:
            if isinstance(rel, UpdateManifest) and rel.version not in by_ver:
                by_ver[rel.version] = rel
        all_releases = sorted(by_ver.values(), key=lambda m: parse_semver(m.version), reverse=True)

        with self._lock:
            now = self._clock()
            self._status.last_check_epoch = now
            self._status.last_check_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
            self._status.available_releases = all_releases
            installed = self._status.installed_version
            upgrades = [m.version for m in all_releases if is_newer_version(m.version, installed)]
            self._status.upgrade_versions = upgrades
            self._status.releases_history_warning = releases_warning
            self._last_checked_installed_version = installed

            # Default update selection is ALWAYS newest available release
            default_rel = all_releases[0] if all_releases else manifest
            self._apply_selected_manifest_locked(default_rel)
            self._refresh_rollback_catalog_locked()
            self._status.error_message = ""
            self._save_persisted_state()

        self._log(
            "INFO",
            f"Update check result: {self._status.last_result}",
            step="UpdateCheck",
            target_version=default_rel.version,
        )
        return self.status()

    def select_target_version(self, version: str) -> UpdateStatus:
        """Select a specific release version from the available catalog (defaults to newest on check)."""
        norm = str(parse_semver(version))
        with self._lock:
            match = next((m for m in self._status.available_releases if m.version == norm), None)
            if match is None:
                raise ValueError(f"Release version {norm!r} is not in the available releases list.")
            self._apply_selected_manifest_locked(match)
            self._status.error_message = ""
            return self.status()

    def select_rollback_version(self, version: str) -> UpdateStatus:
        """Select an older version (< installed) for rollback."""
        norm = str(parse_semver(version))
        with self._lock:
            self._refresh_rollback_catalog_locked()
            if norm not in self._status.rollback_versions:
                raise ValueError(f"Rollback version {norm!r} is not available.")
            self._status.selected_rollback_version = norm
            return self.status()

    def import_local_rollback_installer(
        self,
        source_path: Path,
        version_override: str = "",
    ) -> tuple[str, Path, UpdateStatus]:
        """Validate and cache a local older setup .exe (e.g. from GitHub Actions artifacts) for rollback."""
        with self._lock:
            installed = self._status.installed_version
        ver, dest = import_rollback_installer(
            source_path=source_path,
            updates_dir=self.updates_dir,
            installed_version=installed,
            version_override=version_override,
            data_dir=self.paths.home,
            expected_publisher=self._config.expected_publisher,
            require_signature=self._config.require_signature,
            signature_checker=self._signature_checker,
        )
        with self._lock:
            self._refresh_rollback_catalog_locked()
            self._status.selected_rollback_version = ver
            self._status.last_result = f"Imported rollback installer v{ver} ({dest.name})."
            self._status.error_message = ""
            self._save_persisted_state()
            st = self.status()
        self._log(
            "INFO",
            f"Imported local rollback installer v{ver}: {dest}",
            step="UpdateRollback",
            target_version=ver,
        )
        return ver, dest, st

    def newer_cached_installers(self, keep_version: str = "") -> list[Path]:
        with self._lock:
            ref = keep_version or self._status.installed_version
        return list_newer_cached_installers(self.updates_dir, ref)

    def delete_downloaded_updates(self, keep_version: str = "") -> list[Path]:
        """Delete downloaded update installers strictly newer than `keep_version` cleanly."""
        with self._lock:
            ref = keep_version or self._status.installed_version
        deleted = delete_newer_installers(self.updates_dir, ref)
        with self._lock:
            cur_path = self._status.installer_path
            if cur_path is not None and not Path(cur_path).exists():
                self._status.installer_path = None
                self._status.installer_size_bytes = 0
                if self._status.manifest is not None:
                    self._apply_selected_manifest_locked(self._status.manifest)
            self._refresh_rollback_catalog_locked()
            if deleted:
                self._status.last_result = f"Deleted {len(deleted)} newer downloaded update file(s)."
                self._save_persisted_state()
        if deleted:
            self._log(
                "INFO",
                f"Deleted {len(deleted)} newer update file(s): {', '.join(p.name for p in deleted)}",
                step="UpdateCleanup",
            )
        return deleted

    def rollback_and_restart(
        self,
        target_version: str = "",
        delete_newer: bool = True,
        progress_cb: Callable[[DownloadProgress], None] | None = None,
        wait_timeout_s: float = 60.0,
        on_request_app_close: Callable[[], None] | None = None,
        launcher: Callable[[Path], None] | None = None,
        target_exe: Path | None = None,
        install_dir: Path | None = None,
    ) -> UpdateStatus:
        """Roll back the installed application to a previous/older release and delete newer cached updates."""
        with self._lock:
            self._refresh_rollback_catalog_locked()
            installed = self._status.installed_version
            chosen_raw = (target_version or self._status.selected_rollback_version or (
                self._status.rollback_versions[0] if self._status.rollback_versions else ""
            )).strip()
            if not chosen_raw:
                self._status.state = UpdateState.FAILED
                self._status.error_message = "No previous or older version is available for rollback."
                return self.status()
            target_ver = str(parse_semver(chosen_raw))
            if compare_versions(target_ver, installed) >= 0:
                self._status.state = UpdateState.FAILED
                self._status.error_message = (
                    f"Rollback target {target_ver} must be older than installed version {installed}."
                )
                return self.status()
            self._status.selected_rollback_version = target_ver
            manifest = next((m for m in self._status.available_releases if m.version == target_ver), None)
            installer_path = self._cached_installer_for(target_ver)
            self._status.error_message = ""

        # Verify local cached rollback installer if present; download from manifest if missing/invalid
        valid_local = False
        if installer_path is not None:
            if manifest is not None:
                vr = self._verifier(
                    installer_path,
                    manifest,
                    expected_publisher=self._config.expected_publisher,
                    require_signature=self._config.require_signature,
                    signature_checker=self._signature_checker,
                )
                valid_local = vr.valid
            else:
                valid_local = is_valid_pe_executable(installer_path)
                if valid_local and self._config.require_signature:
                    checker = self._signature_checker or check_authenticode_signature
                    sig_ok, _, _ = checker(installer_path, self._config.expected_publisher)
                    valid_local = sig_ok

        if not valid_local:
            if manifest is None:
                with self._lock:
                    self._status.state = UpdateState.FAILED
                    self._status.error_message = (
                        f"No valid cached installer or release manifest available for rollback version {target_ver}."
                    )
                    self._status.last_result = self._status.error_message
                return self.status()

            with self._lock:
                self._apply_selected_manifest_locked(manifest)
            dl_st = self.download_and_verify(progress_cb=progress_cb)
            if dl_st.state != UpdateState.READY_TO_INSTALL or not dl_st.installer_path:
                return dl_st
            installer_path = dl_st.installer_path

        if self.ctl is None:
            with self._lock:
                self._status.state = UpdateState.FAILED
                self._status.error_message = "Controller reference missing for safe worker shutdown."
                return self.status()

        with self._lock:
            self._status.state = UpdateState.WAITING_FOR_WORKER
            self._status.error_message = ""

        resolved_exe = Path(target_exe) if target_exe else exe_path()
        resolved_install = Path(install_dir) if install_dir else (app_root() if is_frozen() else None)
        res = prepare_and_launch_update(
            installer_path=installer_path,
            controller=self.ctl,
            current_version=installed,
            target_version=target_ver,
            updates_dir=self.updates_dir,
            target_exe=resolved_exe,
            install_dir=resolved_install,
            system_id=self._system_id(),
            wait_timeout_s=wait_timeout_s,
            launcher=launcher,
            action="rollback",
        )
        if not res.launched:
            with self._lock:
                self._status.state = UpdateState.UP_TO_DATE
                self._status.last_result = res.reason
                self._status.error_message = res.reason
                self._save_persisted_state()
            self._log(
                "WARNING",
                f"Rollback to {target_ver} postponed safely: {res.reason}",
                step="UpdateRollback",
                target_version=target_ver,
            )
            return self.status()

        deleted: list[Path] = []
        if delete_newer:
            deleted = delete_newer_installers(self.updates_dir, target_ver)

        with self._lock:
            self._refresh_rollback_catalog_locked()
            self._status.state = UpdateState.RESTARTING
            extra_msg = f" (deleted {len(deleted)} newer update file(s))" if deleted else ""
            self._status.last_result = f"Rolling back to {target_ver}{extra_msg} and restarting..."
            self._save_persisted_state()

        self._log(
            "INFO",
            f"Launching rollback to {target_ver} cleanly; deleted_newer={len(deleted)} "
            f"({', '.join(p.name for p in deleted) or 'none'}).",
            step="UpdateRollback",
            target_version=target_ver,
        )
        if on_request_app_close:
            on_request_app_close()
        return self.status()

    def cancel_download(self) -> None:
        self._cancel_download = True

    def download_and_verify(
        self,
        progress_cb: Callable[[DownloadProgress], None] | None = None,
    ) -> UpdateStatus:
        with self._lock:
            manifest = self._status.manifest
            if manifest is None:
                self._status.state = UpdateState.FAILED
                self._status.error_message = "Check for updates before downloading."
                return self.status()
            self._cancel_download = False
            self._status.state = UpdateState.DOWNLOADING
            self._status.download_progress = 0
            self._status.downloaded_bytes = 0
            self._status.total_bytes = 0
            self._status.verification_status = "Pending download..."
            self._status.error_message = ""

        def _on_progress(prog: DownloadProgress) -> None:
            with self._lock:
                self._status.download_progress = prog.percent
                self._status.downloaded_bytes = prog.bytes_downloaded
                self._status.total_bytes = prog.total_bytes
            if progress_cb:
                progress_cb(prog)

        try:
            filename = f"Automation-Setup-{manifest.version}.exe"
            installer_path = self._downloader(
                manifest.download_url,
                self.updates_dir,
                filename=filename,
                progress_cb=_on_progress,
                cancel_check=lambda: self._cancel_download,
                headers=self._auth_headers(),
                data_dir=self.paths.home,
            )
            with self._lock:
                self._status.state = UpdateState.DOWNLOAD_COMPLETE
                self._status.installer_path = installer_path
                self._status.installer_size_bytes = installer_path.stat().st_size
                self._status.state = UpdateState.VERIFYING
                self._status.verification_status = "Verifying SHA-256 checksum and executable..."
        except DownloadCancelledError:
            with self._lock:
                self._status.state = UpdateState.UPDATE_AVAILABLE
                self._status.last_result = "Download cancelled."
                self._status.error_message = ""
            self._log("INFO", "Update download cancelled by user.", step="UpdateDownload", target_version=manifest.version)
            return self.status()
        except Exception as exc:
            with self._lock:
                self._status.state = UpdateState.FAILED
                self._status.error_message = f"Download failed: {exc}"
                self._status.last_result = self._status.error_message
                self._save_persisted_state()
            self._log("ERROR", f"Update download failed: {exc}", step="UpdateDownload", target_version=manifest.version)
            return self.status()

        ver_res = self._verifier(
            installer_path,
            manifest,
            expected_publisher=self._config.expected_publisher,
            require_signature=self._config.require_signature,
            signature_checker=self._signature_checker,
        )
        with self._lock:
            self._status.verification_status = ver_res.message
            if not ver_res.valid:
                try:
                    installer_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._status.installer_path = None
                self._status.state = UpdateState.FAILED
                self._status.error_message = ver_res.message
                self._status.last_result = f"Verification failed: {ver_res.message}"
                self._save_persisted_state()
                self._log(
                    "ERROR",
                    f"Installer verification failed: {ver_res.message}",
                    step="UpdateVerify",
                    target_version=manifest.version,
                )
                return self.status()

            self._status.state = UpdateState.READY_TO_INSTALL
            self._status.last_result = f"Ready to install {manifest.version}"
            self._status.error_message = ""
            self._save_persisted_state()

        self._log(
            "INFO",
            f"Downloaded and verified installer ({ver_res.size_bytes:,} bytes): {ver_res.message}",
            step="UpdateVerify",
            target_version=manifest.version,
        )
        return self.status()

    def install_and_restart(
        self,
        wait_timeout_s: float = 60.0,
        on_request_app_close: Callable[[], None] | None = None,
        launcher: Callable[[Path], None] | None = None,
        target_exe: Path | None = None,
        install_dir: Path | None = None,
    ) -> UpdateStatus:
        with self._lock:
            installer_path = self._status.installer_path
            manifest = self._status.manifest
            if not installer_path or not Path(installer_path).is_file() or manifest is None:
                self._status.state = UpdateState.FAILED
                self._status.error_message = "No verified update installer is ready."
                return self.status()

            ver_res = self._verifier(
                installer_path,
                manifest,
                expected_publisher=self._config.expected_publisher,
                require_signature=self._config.require_signature,
                signature_checker=self._signature_checker,
            )
            if not ver_res.valid:
                self._status.state = UpdateState.FAILED
                self._status.verification_status = ver_res.message
                self._status.error_message = f"Refused to run unverified installer: {ver_res.message}"
                return self.status()

            self._status.state = UpdateState.WAITING_FOR_WORKER
            self._status.error_message = ""

        if self.ctl is None:
            with self._lock:
                self._status.state = UpdateState.FAILED
                self._status.error_message = "Controller reference missing for safe worker shutdown."
                return self.status()

        resolved_exe = Path(target_exe) if target_exe else exe_path()
        resolved_install = Path(install_dir) if install_dir else (app_root() if is_frozen() else None)

        res = prepare_and_launch_update(
            installer_path=installer_path,
            controller=self.ctl,
            current_version=self._status.installed_version,
            target_version=manifest.version,
            updates_dir=self.updates_dir,
            target_exe=resolved_exe,
            install_dir=resolved_install,
            system_id=self._system_id(),
            wait_timeout_s=wait_timeout_s,
            launcher=launcher,
        )

        if not res.launched:
            with self._lock:
                self._status.state = UpdateState.READY_TO_INSTALL
                self._status.last_result = res.reason
                self._status.error_message = res.reason
                self._save_persisted_state()
            self._log(
                "WARNING",
                f"Update postponed safely: {res.reason}",
                step="UpdateInstall",
                target_version=manifest.version,
            )
            return self.status()

        with self._lock:
            self._status.state = UpdateState.RESTARTING
            self._status.last_result = f"Installing {manifest.version} and restarting..."
            self._save_persisted_state()
        self._log(
            "INFO",
            f"Launching updater script for {manifest.version} cleanly.",
            step="UpdateInstall",
            target_version=manifest.version,
        )
        if on_request_app_close:
            on_request_app_close()
        return self.status()
