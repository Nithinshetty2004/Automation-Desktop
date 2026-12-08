import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import psutil

from .applog import AppLogger
from .controller import RunState
from .env_service import EnvDocument, EnvService, chrome_restart_required
from .excel_service import ExcelKind, ExcelService
from .files import atomic_replace_from_file, create_verified_backup, file_sha256, file_signature


class RestartPhase(str, Enum):
    IDLE = "idle"
    WAITING_MANUAL = "waiting_manual"
    STOPPING = "stopping"
    TIMED_OUT = "timed_out"
    APPLYING = "applying"
    MONITORING_STARTUP = "monitoring_startup"
    STARTUP_FAILED = "startup_failed"


class RestartBusyError(RuntimeError):
    """Raised when changes arrive during a critical non-interruptible phase."""


@dataclass
class PendingEnvChange:
    loaded_doc: EnvDocument
    candidate_values: dict[str, str]
    removed_keys: set[str] = field(default_factory=set)


@dataclass
class PendingExcelChange:
    kind: ExcelKind
    staged_path: Path
    source_name: str = ""


@dataclass
class AppliedArtifact:
    label: str
    target_path: Path
    backup_path: Path | None
    applied_sha256: str


@dataclass
class RollbackReport:
    restored: list[tuple[Path, Path]] = field(default_factory=list)
    preserved_failed: list[Path] = field(default_factory=list)
    skipped_modified: list[Path] = field(default_factory=list)
    skipped_no_backup: list[Path] = field(default_factory=list)


@dataclass
class SafeRestartStatus:
    phase: RestartPhase = RestartPhase.IDLE
    pending_labels: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0
    timeout_s: float = 1800.0
    chrome_restart_needed: bool = False
    failure_reason: str = ""
    rollback_items: list[AppliedArtifact] = field(default_factory=list)
    last_error: str = ""
    applied_count: int = 0


@dataclass
class ApplyResult:
    applied_immediately: bool
    restarted: bool
    restart_pending: bool
    chrome_restarted: bool = False
    applied_labels: list[str] = field(default_factory=list)


class ChromeManager:
    """Closes only the automation Chrome instance when Chrome settings change."""

    def __init__(self, logger: AppLogger | None = None):
        self.logger = logger

    def close_automation_chrome(self, old_env: dict[str, str], home: Path) -> int:
        old_port = (old_env.get("DEBUG_PORT") or "9222").strip()
        prof_raw = (old_env.get("CHROME_PROFILE_DIR") or "chrome_profile").strip()
        old_profile = str((Path(home) / prof_raw).resolve()).casefold()
        port_flag = f"--remote-debugging-port={old_port}".casefold()

        killed = 0
        targets = []
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if "chrome" not in name:
                    continue
                cmdline = " ".join(proc.info.get("cmdline") or []).casefold()
                if port_flag in cmdline or (old_profile and old_profile in cmdline):
                    targets.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        for proc in targets:
            try:
                proc.terminate()
                killed += 1
            except psutil.Error:
                pass
        if targets:
            _, alive = psutil.wait_procs(targets, timeout=3.0)
            for proc in alive:
                try:
                    proc.kill()
                except psutil.Error:
                    pass
        if self.logger:
            self.logger.info(f"Closed {killed} automation Chrome process(es) due to Chrome settings change.")
        return killed


class SafeRestartService:
    """Coordinates safe config/Excel updates across worker states and startup failure recovery."""

    def __init__(
        self,
        controller,
        env_service: EnvService,
        excel_service: ExcelService,
        chrome_manager: ChromeManager | None = None,
        logger: AppLogger | None = None,
        graceful_timeout_s: float = 1800.0,
        startup_monitor_s: float = 60.0,
        poll_interval_s: float = 0.25,
        clock=time.monotonic,
        auto_thread: bool = True,
    ):
        self.ctl = controller
        self.env_service = env_service
        self.excel_service = excel_service
        self.chrome_manager = chrome_manager or ChromeManager(logger=logger)
        self.logger = logger
        self.graceful_timeout_s = float(graceful_timeout_s)
        self.startup_monitor_s = float(startup_monitor_s)
        self.poll_interval_s = float(poll_interval_s)
        self._clock = clock
        self._auto_thread = auto_thread

        self._lock = threading.RLock()
        self._phase = RestartPhase.IDLE
        self._pending_env: PendingEnvChange | None = None
        self._pending_excel: dict[ExcelKind, PendingExcelChange] = {}
        self._stop_started_at: float = 0.0
        self._restarted_at: float = 0.0
        self._ever_reached_running: bool = False
        self._user_stopped_during_monitor: bool = False
        self._rollback_items: list[AppliedArtifact] = []
        self._failure_reason: str = ""
        self._last_error: str = ""
        self._applied_count: int = 0
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def _log(self, msg: str, level: str = "INFO") -> None:
        if self.logger:
            self.logger.log(msg, level=level)

    def _pending_labels_unlocked(self) -> list[str]:
        labels = []
        if self._pending_env is not None:
            labels.append(".env")
        for kind in (ExcelKind.WORKLIST, ExcelKind.THANA):
            if kind in self._pending_excel:
                labels.append(self._pending_excel[kind].source_name or kind.value)
        return labels

    def _chrome_needed_unlocked(self) -> bool:
        if self._pending_env is None:
            return False
        old_vals = self._pending_env.loaded_doc.values
        return chrome_restart_required(
            old_vals, self._pending_env.candidate_values, self.ctl.paths.home,
        )

    def status(self) -> SafeRestartStatus:
        with self._lock:
            now = self._clock()
            elapsed = 0.0
            if self._phase in (RestartPhase.STOPPING, RestartPhase.TIMED_OUT) and self._stop_started_at:
                elapsed = max(0.0, now - self._stop_started_at)
            return SafeRestartStatus(
                phase=self._phase,
                pending_labels=self._pending_labels_unlocked(),
                elapsed_s=elapsed,
                timeout_s=self.graceful_timeout_s,
                chrome_restart_needed=self._chrome_needed_unlocked(),
                failure_reason=self._failure_reason,
                rollback_items=list(self._rollback_items),
                last_error=self._last_error,
                applied_count=self._applied_count,
            )

    def _ensure_monitor_thread(self) -> None:
        if not self._auto_thread:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="SafeRestartMonitor", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                active = self._phase in (
                    RestartPhase.WAITING_MANUAL,
                    RestartPhase.STOPPING,
                    RestartPhase.TIMED_OUT,
                    RestartPhase.MONITORING_STARTUP,
                )
            if not active:
                break
            self.tick()
            self._stop_event.wait(self.poll_interval_s)

    def _cleanup_staging_unlocked(self) -> None:
        for item in self._pending_excel.values():
            try:
                Path(item.staged_path).unlink(missing_ok=True)
            except OSError:
                pass
        self._pending_excel.clear()
        self._pending_env = None

    def _merge_changes_unlocked(
        self,
        env_change: PendingEnvChange | None = None,
        excel_changes: list[PendingExcelChange] | None = None,
    ) -> None:
        if env_change is not None:
            self._pending_env = env_change
        for ex in excel_changes or ():
            prev = self._pending_excel.get(ex.kind)
            if prev is not None and prev.staged_path != ex.staged_path:
                try:
                    Path(prev.staged_path).unlink(missing_ok=True)
                except OSError:
                    pass
            self._pending_excel[ex.kind] = ex

    def apply_env_change(
        self,
        loaded_doc: EnvDocument,
        candidate_values: dict[str, str],
        removed_keys: set[str] | None = None,
    ) -> ApplyResult:
        """Validate and apply an .env update immediately if stopped, or via Safe Restart if running."""
        # Validate, check authorization, and check external modification upfront.
        self.env_service.prepare_save(loaded_doc, candidate_values, removed_keys=removed_keys)
        return self.request_changes(
            env_change=PendingEnvChange(
                loaded_doc=loaded_doc,
                candidate_values=dict(candidate_values),
                removed_keys=set(removed_keys or ()),
            )
        )

    def apply_excel_upload(self, kind: ExcelKind, source_path: Path) -> ApplyResult:
        """Validate, stage, and apply an Excel upload immediately if stopped, or via Safe Restart."""
        staged, _result = self.excel_service.stage_upload(kind, source_path)
        pending = PendingExcelChange(
            kind=ExcelKind(kind),
            staged_path=staged,
            source_name=Path(source_path).name,
        )
        try:
            return self.request_changes(excel_changes=[pending])
        except Exception:
            staged.unlink(missing_ok=True)
            raise

    def request_changes(
        self,
        env_change: PendingEnvChange | None = None,
        excel_changes: list[PendingExcelChange] | None = None,
    ) -> ApplyResult:
        """Apply pending changes safely according to the current worker state."""
        with self._lock:
            if self._phase == RestartPhase.APPLYING:
                raise RestartBusyError("A restart is currently applying changes. Please wait.")

            self._last_error = ""

            # If recovering from startup failure or monitoring startup, clear old watch state
            if self._phase in (RestartPhase.MONITORING_STARTUP, RestartPhase.STARTUP_FAILED):
                self._rollback_items.clear()
                self._failure_reason = ""
                self._phase = RestartPhase.IDLE

            worker_state = self.ctl.state

            # Case 1: Worker is STOPPED -> apply immediately, keep worker stopped.
            if worker_state == RunState.STOPPED and self._phase == RestartPhase.IDLE:
                self._merge_changes_unlocked(env_change=env_change, excel_changes=excel_changes)
                applied, chrome_restarted = self._apply_pending_unlocked()
                self._applied_count += 1
                return ApplyResult(
                    applied_immediately=True,
                    restarted=False,
                    restart_pending=False,
                    chrome_restarted=chrome_restarted,
                    applied_labels=[a.label for a in applied],
                )

            # Case 2: Already pending restart (WAITING_MANUAL, STOPPING, TIMED_OUT) -> merge safely!
            if self._phase in (RestartPhase.WAITING_MANUAL, RestartPhase.STOPPING, RestartPhase.TIMED_OUT):
                self._merge_changes_unlocked(env_change=env_change, excel_changes=excel_changes)
                self._log(f"Merged compatible changes into pending Safe Restart: {self._pending_labels_unlocked()}")
                return ApplyResult(
                    applied_immediately=False,
                    restarted=False,
                    restart_pending=True,
                )

            # Case 3: Worker is active (STARTING, RUNNING, WAITING_MANUAL, STOPPING)
            self._merge_changes_unlocked(env_change=env_change, excel_changes=excel_changes)
            if worker_state == RunState.WAITING_MANUAL:
                self._phase = RestartPhase.WAITING_MANUAL
                self._log(
                    f"Safe Restart queued ({self._pending_labels_unlocked()}): "
                    "waiting for manual submission to complete."
                )
            else:
                self._phase = RestartPhase.STOPPING
                self._stop_started_at = self._clock()
                self.ctl.stop()
                self._log(
                    f"Safe Restart requested ({self._pending_labels_unlocked()}): "
                    "graceful stop requested."
                )

            self._ensure_monitor_thread()
            return ApplyResult(
                applied_immediately=False,
                restarted=False,
                restart_pending=True,
            )

    def _apply_pending_unlocked(self) -> tuple[list[AppliedArtifact], bool]:
        """Apply all staged env and Excel changes atomically and track rollback artifacts."""
        applied: list[AppliedArtifact] = []
        chrome_needed = False

        if self._pending_env is not None:
            env_req = self._pending_env
            old_env = dict(env_req.loaded_doc.values)
            backup_path, _changes, _rendered = self.env_service.save_now(
                env_req.loaded_doc,
                env_req.candidate_values,
                removed_keys=env_req.removed_keys,
            )
            new_env = self.env_service.load().values
            chrome_needed = chrome_restart_required(old_env, new_env, self.ctl.paths.home)
            applied.append(AppliedArtifact(
                label=".env",
                target_path=self.env_service.env_path,
                backup_path=backup_path,
                applied_sha256=file_sha256(self.env_service.env_path),
            ))
            if chrome_needed:
                self.chrome_manager.close_automation_chrome(old_env, self.ctl.paths.home)

        for kind in (ExcelKind.WORKLIST, ExcelKind.THANA):
            if kind in self._pending_excel:
                ex = self._pending_excel[kind]
                backup_path, target_path, _val = self.excel_service.replace_now(kind, ex.staged_path)
                applied.append(AppliedArtifact(
                    label=target_path.name,
                    target_path=target_path,
                    backup_path=backup_path,
                    applied_sha256=file_sha256(target_path),
                ))

        self._cleanup_staging_unlocked()
        return applied, chrome_needed

    def _complete_stop_and_restart_unlocked(self) -> None:
        self._phase = RestartPhase.APPLYING
        try:
            applied, chrome_restarted = self._apply_pending_unlocked()
        except Exception as exc:
            self._cleanup_staging_unlocked()
            self._last_error = str(exc)
            self._phase = RestartPhase.IDLE
            self._log(f"Safe Restart failed while applying changes: {exc}", level="ERROR")
            return

        self._rollback_items = applied
        self._failure_reason = ""
        self._ever_reached_running = False
        self._user_stopped_during_monitor = False
        try:
            self.ctl.start()
        except Exception as exc:
            self._last_error = f"Failed to start worker after applying changes: {exc}"
            self._failure_reason = self._last_error
            self._phase = RestartPhase.STARTUP_FAILED
            self._log(self._last_error, level="ERROR")
            return

        self._restarted_at = self._clock()
        self._applied_count += 1
        self._phase = RestartPhase.MONITORING_STARTUP
        self._log(
            f"Safe Restart applied ({[a.label for a in applied]}), "
            f"chrome_restarted={chrome_restarted}; worker restarted and monitoring startup."
        )

    def tick(self) -> SafeRestartStatus:
        """Advance the Safe Restart state machine. Safe to call from UI timer or monitor thread."""
        with self._lock:
            now = self._clock()
            worker_state = self.ctl.state

            if self._phase == RestartPhase.WAITING_MANUAL:
                if worker_state == RunState.STOPPED:
                    self._complete_stop_and_restart_unlocked()
                elif worker_state != RunState.WAITING_MANUAL:
                    # Manual submission confirmed; now proceed with graceful stop.
                    self._phase = RestartPhase.STOPPING
                    self._stop_started_at = now
                    self.ctl.stop()
                    self._log("Manual submission completed; requesting graceful stop for Safe Restart.")

            elif self._phase == RestartPhase.STOPPING:
                if worker_state == RunState.STOPPED:
                    self._complete_stop_and_restart_unlocked()
                elif worker_state == RunState.WAITING_MANUAL:
                    # Worker entered manual confirm before stopping; do not interrupt it.
                    self.ctl.cancel_stop()
                    self._phase = RestartPhase.WAITING_MANUAL
                    self._log("Worker entered manual submission; pausing Safe Restart until Continue.")
                elif (now - self._stop_started_at) >= self.graceful_timeout_s:
                    self._phase = RestartPhase.TIMED_OUT
                    self._log("Safe Restart graceful stop timed out; awaiting user action.", level="WARN")

            elif self._phase == RestartPhase.TIMED_OUT:
                if worker_state == RunState.STOPPED:
                    self._complete_stop_and_restart_unlocked()

            elif self._phase == RestartPhase.MONITORING_STARTUP:
                if worker_state in (RunState.RUNNING, RunState.WAITING_MANUAL):
                    self._ever_reached_running = True

                if worker_state == RunState.STOPPED:
                    exit_code = self.ctl.last_exit_code
                    if self._user_stopped_during_monitor:
                        self._phase = RestartPhase.IDLE
                        self._rollback_items.clear()
                    elif exit_code not in (None, 0) or not self._ever_reached_running:
                        self._failure_reason = (
                            f"Worker exited during startup monitoring (exit code {exit_code})."
                            if exit_code not in (None, 0)
                            else "Worker exited before becoming ready."
                        )
                        self._phase = RestartPhase.STARTUP_FAILED
                        self._log(f"Startup failure detected: {self._failure_reason}", level="ERROR")
                    else:
                        # Clean completion (exit code 0 after running)
                        self._phase = RestartPhase.IDLE
                        self._rollback_items.clear()
                elif (now - self._restarted_at) >= self.startup_monitor_s:
                    self._phase = RestartPhase.IDLE
                    self._rollback_items.clear()
                    self._log("Startup monitoring passed; new configuration is stable.")

            return self.status()

    def cancel_restart(self) -> bool:
        """Cancel a pending restart without modifying target files."""
        with self._lock:
            if self._phase not in (
                RestartPhase.WAITING_MANUAL,
                RestartPhase.STOPPING,
                RestartPhase.TIMED_OUT,
            ):
                return False
            self.ctl.cancel_stop()
            self._cleanup_staging_unlocked()
            self._phase = RestartPhase.IDLE
            self._log("Pending Safe Restart cancelled by user.")
            return True

    def continue_waiting(self) -> bool:
        """Reset the graceful-stop timeout window and keep waiting."""
        with self._lock:
            if self._phase != RestartPhase.TIMED_OUT:
                return False
            self._stop_started_at = self._clock()
            self._phase = RestartPhase.STOPPING
            self._log("User chose to continue waiting for graceful stop.")
            return True

    def confirm_force_stop(self) -> bool:
        """Force-stop the worker after explicit user confirmation, then apply changes and restart."""
        with self._lock:
            if self._phase not in (RestartPhase.TIMED_OUT, RestartPhase.STOPPING, RestartPhase.WAITING_MANUAL):
                return False
            self._log("User confirmed Force Stop during Safe Restart.", level="WARN")
            self.ctl.force_stop()
            if self.ctl.state == RunState.STOPPED:
                self._complete_stop_and_restart_unlocked()
                return True
            return False

    def note_user_stop(self) -> None:
        """Mark that the user intentionally stopped the worker during startup monitoring."""
        with self._lock:
            if self._phase == RestartPhase.MONITORING_STARTUP:
                self._user_stopped_during_monitor = True

    def confirm_rollback(self) -> RollbackReport:
        """Restore backed-up files after explicit user confirmation.

        Preserves failed files for troubleshooting and refuses to overwrite newer user edits.
        """
        with self._lock:
            if self._phase != RestartPhase.STARTUP_FAILED:
                raise RuntimeError("No startup failure rollback is currently pending.")

            report = RollbackReport()
            backups_dir = self.env_service.backups_dir

            for item in self._rollback_items:
                target = Path(item.target_path)
                if item.backup_path is None or not Path(item.backup_path).is_file():
                    report.skipped_no_backup.append(target)
                    self._log(f"Rollback skipped for {target.name}: no backup file available.", level="WARN")
                    continue

                current_sig = file_signature(target)
                if not current_sig[0] or current_sig[3] != item.applied_sha256:
                    report.skipped_modified.append(target)
                    self._log(
                        f"Rollback skipped for {target.name}: file was modified after restart; "
                        "newer user changes preserved.",
                        level="WARN",
                    )
                    continue

                preserved = create_verified_backup(target, backups_dir, tag="failed")
                if preserved is not None:
                    report.preserved_failed.append(preserved)

                atomic_replace_from_file(item.backup_path, target)
                report.restored.append((target, Path(item.backup_path)))
                self._log(
                    f"Rolled back {target.name} from backup {Path(item.backup_path).name}; "
                    f"preserved failed file as {preserved.name if preserved else 'none'}."
                )

            self._rollback_items.clear()
            self._failure_reason = ""
            self._phase = RestartPhase.IDLE
            return report

    def dismiss_rollback(self) -> None:
        with self._lock:
            if self._phase == RestartPhase.STARTUP_FAILED:
                self._rollback_items.clear()
                self._failure_reason = ""
                self._phase = RestartPhase.IDLE
                self._log("User dismissed startup failure recovery prompt.")
