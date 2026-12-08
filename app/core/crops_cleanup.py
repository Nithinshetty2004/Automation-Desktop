import json
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from .applog import AppLogger
from .controller import RunState

DEFAULT_INTERVAL_S = 3600.0  # 60 minutes
DEFAULT_ACTIVE_GRACE_S = 60.0


@dataclass
class CropsCleanupReport:
    files_examined: int = 0
    files_deleted: int = 0
    files_skipped: int = 0
    errors: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    skipped_reasons: list[str] = field(default_factory=list)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400):
            return True
    except OSError:
        return False
    return False


def _pid_alive(pid_val) -> bool:
    try:
        pid = int(pid_val)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    return psutil.pid_exists(pid)


class CropsCleanupService:
    """Clears inactive crops under `crops_dir` every 60 elapsed minutes while a worker is running."""

    def __init__(
        self,
        crops_dir: Path,
        logger: AppLogger | None = None,
        interval_s: float = DEFAULT_INTERVAL_S,
        active_grace_s: float = DEFAULT_ACTIVE_GRACE_S,
        clock=time.monotonic,
        wall_clock=time.time,
        auto_thread: bool = True,
    ):
        self.crops_dir = Path(crops_dir)
        self.logger = logger
        self.interval_s = float(interval_s)
        self.active_grace_s = float(active_grace_s)
        self._clock = clock
        self._wall_clock = wall_clock
        self._auto_thread = auto_thread

        self._lock = threading.RLock()
        self._cleanup_lock = threading.Lock()
        self._active = False
        self._last_run_at: float = 0.0
        self._system_id: str = ""
        self._run_id: str = ""
        self._cleaning = False
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._active

    def sync_worker(self, state: RunState, system_id: str = "", run_id: str = "") -> None:
        """Start/stop the single elapsed-time scheduler to match worker lifecycle."""
        with self._lock:
            worker_active = state != RunState.STOPPED
            if worker_active:
                if not self._active:
                    self._active = True
                    self._last_run_at = self._clock()
                    self._system_id = system_id
                    self._run_id = run_id
                    self._ensure_scheduler_thread_unlocked()
                else:
                    if system_id:
                        self._system_id = system_id
                    if run_id:
                        self._run_id = run_id
            else:
                self._stop_unlocked()

    def _stop_unlocked(self) -> None:
        self._active = False
        self._stop_event.set()

    def shutdown(self) -> None:
        with self._lock:
            self._stop_unlocked()
            sched = self._scheduler_thread
            worker = self._worker_thread
        if sched is not None and sched.is_alive():
            sched.join(timeout=2.0)
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)

    def _ensure_scheduler_thread_unlocked(self) -> None:
        if not self._auto_thread:
            return
        if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
            return
        self._stop_event.clear()
        t = threading.Thread(target=self._scheduler_loop, name="CropsCleanupScheduler", daemon=True)
        self._scheduler_thread = t
        t.start()

    def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            wait_s = min(5.0, max(0.05, self.interval_s / 4.0))
            if self._stop_event.wait(wait_s):
                break
            self.tick()

    def tick(self) -> bool:
        """Check elapsed time and trigger background cleanup when `interval_s` has elapsed."""
        with self._lock:
            if not self._active or self._cleaning:
                return False
            now = self._clock()
            if (now - self._last_run_at) < self.interval_s:
                return False
            self._last_run_at = now
            self._cleaning = True
            sys_id = self._system_id
            run_id = self._run_id

        if self._auto_thread:
            t = threading.Thread(
                target=self._run_cleanup_task,
                args=(sys_id, run_id),
                name="CropsCleanupWorker",
                daemon=True,
            )
            with self._lock:
                self._worker_thread = t
            t.start()
        else:
            self._run_cleanup_task(sys_id, run_id)
        return True

    def _run_cleanup_task(self, system_id: str, run_id: str) -> None:
        try:
            self.cleanup_once(system_id=system_id, run_id=run_id)
        finally:
            with self._lock:
                self._cleaning = False

    def _is_within_crops_dir(self, path: Path) -> bool:
        try:
            root = self.crops_dir.resolve()
            if _is_reparse_or_symlink(path):
                return False
            resolved = path.resolve()
            return resolved != root and resolved.is_relative_to(root)
        except OSError:
            return False

    def _active_stems(self, wall_now: float) -> set[str]:
        active: set[str] = set()
        if not self.crops_dir.is_dir():
            return active

        for item in self.crops_dir.iterdir():
            name = item.name
            if item.is_file() and name.startswith(".active_") and name.endswith(".lock"):
                stem = name[len(".active_") : -len(".lock")]
                try:
                    data = json.loads(item.read_text(encoding="utf-8"))
                    pid_live = _pid_alive(data.get("pid"))
                    recent = (wall_now - item.stat().st_mtime) <= self.active_grace_s
                    if pid_live or recent:
                        active.add(stem)
                except (OSError, ValueError):
                    if (wall_now - item.stat().st_mtime) <= self.active_grace_s:
                        active.add(stem)

            elif item.is_dir():
                in_use = item / ".in_use"
                if in_use.is_file():
                    try:
                        pid_txt = in_use.read_text(encoding="utf-8").strip()
                        if _pid_alive(pid_txt) or (wall_now - in_use.stat().st_mtime) <= self.active_grace_s:
                            active.add(name)
                    except OSError:
                        active.add(name)
        return active

    def _dir_recently_modified(self, folder: Path, wall_now: float) -> bool:
        try:
            if (wall_now - folder.stat().st_mtime) <= self.active_grace_s:
                return True
            for root_dir, _dirs, files in os.walk(folder, followlinks=False):
                for fn in files:
                    fp = Path(root_dir) / fn
                    try:
                        if (wall_now - fp.stat().st_mtime) <= self.active_grace_s:
                            return True
                    except OSError:
                        return True
        except OSError:
            return True
        return False

    def cleanup_once(self, system_id: str = "", run_id: str = "") -> CropsCleanupReport:
        """Delete inactive crop files inside `crops_dir` safely."""
        with self._cleanup_lock:
            started = self._clock()
            wall_now = self._wall_clock()
            report = CropsCleanupReport()

            if not self.crops_dir.is_dir():
                report.duration_s = round(max(0.0, self._clock() - started), 4)
                self._log_report(report, system_id, run_id)
                return report

            active_stems = self._active_stems(wall_now)
            for entry in sorted(self.crops_dir.iterdir()):
                if not self._is_within_crops_dir(entry):
                    continue

                if entry.is_file():
                    if entry.name.startswith(".active_") and entry.name.endswith(".lock"):
                        stem = entry.name[len(".active_") : -len(".lock")]
                        if stem in active_stems:
                            report.files_examined += 1
                            report.files_skipped += 1
                            report.skipped_reasons.append(f"{entry.name}: active lock")
                            continue
                    report.files_examined += 1
                    self._delete_file(entry, report)
                    continue

                if entry.is_dir():
                    if entry.name in active_stems or self._dir_recently_modified(entry, wall_now):
                        files_inside = [p for p in entry.rglob("*") if p.is_file()]
                        report.files_examined += len(files_inside)
                        report.files_skipped += len(files_inside)
                        report.skipped_reasons.append(f"{entry.name}: active or recently modified")
                        continue

                    # Walk bottom-up inside entry without following symlinks
                    for dirpath, dirnames, filenames in os.walk(entry, topdown=False, followlinks=False):
                        dp = Path(dirpath)
                        if not self._is_within_crops_dir(dp):
                            continue
                        for fn in filenames:
                            fp = dp / fn
                            report.files_examined += 1
                            if not self._is_within_crops_dir(fp):
                                report.files_skipped += 1
                                continue
                            self._delete_file(fp, report)
                        for dn in dirnames:
                            sub = dp / dn
                            if self._is_within_crops_dir(sub):
                                try:
                                    if not any(sub.iterdir()):
                                        sub.rmdir()
                                except OSError:
                                    pass

                    try:
                        if not any(entry.iterdir()):
                            entry.rmdir()
                    except OSError:
                        pass

            report.duration_s = round(max(0.0, self._clock() - started), 4)
            self._log_report(report, system_id, run_id)
            return report

    def _delete_file(self, fp: Path, report: CropsCleanupReport) -> None:
        try:
            with fp.open("r+b"):
                pass
            os.unlink(fp)
            report.files_deleted += 1
        except PermissionError as exc:
            report.files_skipped += 1
            report.skipped_reasons.append(f"{fp.name}: locked ({exc})")
        except OSError as exc:
            report.files_skipped += 1
            report.errors.append(f"{fp}: {exc}")

    def _log_report(self, report: CropsCleanupReport, system_id: str, run_id: str) -> None:
        if not self.logger:
            return
        level = "WARNING" if report.errors else "INFO"
        self.logger.log(
            f"Crops cleanup: examined={report.files_examined}, deleted={report.files_deleted}, "
            f"skipped={report.files_skipped}, errors={len(report.errors)}, duration={report.duration_s:.3f}s",
            level=level,
            category="system",
            system_id=system_id or self._system_id or None,
            run_id=run_id or self._run_id,
            step="CropsCleanup",
            extra={
                "files_examined": report.files_examined,
                "files_deleted": report.files_deleted,
                "files_skipped": report.files_skipped,
                "errors": report.errors[:20],
                "duration_s": report.duration_s,
            },
        )
