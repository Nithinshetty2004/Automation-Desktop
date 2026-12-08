import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .applog import AppLogger

DEFAULT_RETENTION_HOURS = 96.0
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PRESERVED_ROOT_NAMES = frozenset({"app.log", ".legacy_runlog_migrated.json"})


@dataclass
class RetentionReport:
    examined: int = 0
    deleted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    removed_dirs: list[str] = field(default_factory=list)


class LogRetentionService:
    """Deletes runtime log files under `logs_dir` older than 96 hours while preserving active logs."""

    def __init__(
        self,
        logs_dir: Path,
        control_dir: Path | None = None,
        retention_hours: float = DEFAULT_RETENTION_HOURS,
        logger: AppLogger | None = None,
        clock=time.time,
    ):
        self.logs_dir = Path(logs_dir)
        self.control_dir = Path(control_dir) if control_dir else None
        self.retention_hours = float(retention_hours)
        self.logger = logger
        self._clock = clock
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._stopped = False

    def _active_terminal_log_name(self) -> str | None:
        if not self.control_dir:
            return None
        worker_json = self.control_dir / "worker.json"
        if not worker_json.is_file():
            return None
        try:
            data = json.loads(worker_json.read_text(encoding="utf-8"))
            log_file = data.get("log_file")
            return Path(log_file).name if log_file else None
        except (OSError, ValueError):
            return None

    def _today_folder_name(self, now_epoch: float) -> str:
        return datetime.fromtimestamp(now_epoch).astimezone().strftime("%Y-%m-%d")

    def _is_within_logs_dir(self, candidate: Path) -> bool:
        try:
            root = self.logs_dir.resolve()
            if candidate.is_symlink():
                return False
            st = os.lstat(candidate)
            if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400):
                return False
            resolved = candidate.resolve()
            return resolved != root and resolved.is_relative_to(root)
        except OSError:
            return False

    def cleanup_once(self) -> RetentionReport:
        with self._lock:
            report = RetentionReport()
            if not self.logs_dir.is_dir():
                return report

            now = float(self._clock())
            cutoff_s = self.retention_hours * 3600.0
            today_folder = self._today_folder_name(now)
            active_term = self._active_terminal_log_name()

            for root_item in sorted(self.logs_dir.iterdir()):
                if not self._is_within_logs_dir(root_item):
                    continue

                if root_item.is_dir() and _DATE_DIR_RE.match(root_item.name):
                    is_today = (root_item.name == today_folder)
                    for log_file in sorted(root_item.iterdir()):
                        if not log_file.is_file() or not self._is_within_logs_dir(log_file):
                            continue
                        report.examined += 1
                        if is_today:
                            report.skipped.append(f"{root_item.name}/{log_file.name} (active today)")
                            continue
                        self._maybe_delete(log_file, f"{root_item.name}/{log_file.name}", now, cutoff_s, report)

                    # Remove empty date folders older than today
                    if not is_today:
                        try:
                            if not any(root_item.iterdir()):
                                root_item.rmdir()
                                report.removed_dirs.append(root_item.name)
                        except OSError:
                            pass

                elif root_item.is_file():
                    if root_item.name in _PRESERVED_ROOT_NAMES:
                        continue
                    if root_item.suffix not in (".log", ".jsonl"):
                        continue
                    report.examined += 1
                    if active_term and root_item.name == active_term:
                        report.skipped.append(f"{root_item.name} (active worker)")
                        continue
                    self._maybe_delete(root_item, root_item.name, now, cutoff_s, report)

            if self.logger and (report.deleted or report.errors):
                self.logger.info(
                    f"Log retention cleanup: examined={report.examined}, "
                    f"deleted={len(report.deleted)}, skipped={len(report.skipped)}, errors={len(report.errors)}",
                    step="LogRetention",
                    extra={
                        "deleted": report.deleted[:50],
                        "errors": report.errors[:20],
                    },
                )
            return report

    def _maybe_delete(
        self,
        path: Path,
        label: str,
        now: float,
        cutoff_s: float,
        report: RetentionReport,
    ) -> None:
        try:
            st = path.stat()
        except OSError as exc:
            report.errors.append(f"{label}: {exc}")
            return

        age_s = now - st.st_mtime
        if age_s <= cutoff_s:
            report.skipped.append(f"{label} (age {age_s / 3600:.1f}h <= {self.retention_hours:.0f}h)")
            return

        try:
            # Verify the file is not exclusively locked before deleting on Windows
            with path.open("r+b"):
                pass
            os.unlink(path)
            report.deleted.append(label)
        except PermissionError as exc:
            report.skipped.append(f"{label} (locked: {exc})")
        except OSError as exc:
            report.errors.append(f"{label}: {exc}")

    def start_periodic(self, interval_s: float = 86400.0) -> None:
        self._stopped = False
        self._schedule_next(interval_s)

    def _schedule_next(self, interval_s: float) -> None:
        if self._stopped:
            return
        timer = threading.Timer(interval_s, self._on_timer, args=(interval_s,))
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _on_timer(self, interval_s: float) -> None:
        if self._stopped:
            return
        try:
            self.cleanup_once()
        finally:
            self._schedule_next(interval_s)

    def stop(self) -> None:
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
