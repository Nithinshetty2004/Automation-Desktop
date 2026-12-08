from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from .applog import LogEntry, LogQuery, LogService


@dataclass(frozen=True)
class RunHistoryEntry:
    run_id: str
    start_time: str
    end_time: str
    processing_mode: str
    total_deeds: int
    successful_deeds: int
    failed_deeds: int
    final_status: str
    start_epoch: float = 0.0


@dataclass(frozen=True)
class DiskSpaceInfo:
    free_bytes: int
    total_bytes: int
    free_gb: float
    total_gb: float
    used_percent: int
    display: str


@dataclass(frozen=True)
class ChromeStatusInfo:
    connected: bool
    detail: str
    debug_port: str


def disk_space_summary(target: Path) -> DiskSpaceInfo | None:
    try:
        probe = Path(target)
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        usage = shutil.disk_usage(probe)
        gb = 1024 ** 3
        free_gb = usage.free / gb
        total_gb = usage.total / gb
        used_pct = int(round(((usage.total - usage.free) / usage.total) * 100)) if usage.total > 0 else 0
        return DiskSpaceInfo(
            free_bytes=usage.free,
            total_bytes=usage.total,
            free_gb=free_gb,
            total_gb=total_gb,
            used_percent=used_pct,
            display=f"{free_gb:.1f} GB free of {total_gb:.1f} GB",
        )
    except OSError:
        return None


def chrome_connection_summary(env_values: dict[str, str] | None = None) -> ChromeStatusInfo:
    port_str = str((env_values or {}).get("DEBUG_PORT") or "9222").strip() or "9222"
    try:
        port_num = int(port_str)
    except ValueError:
        return ChromeStatusInfo(False, f"Invalid port ({port_str})", port_str)

    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.laddr and conn.laddr.port == port_num and conn.status == psutil.CONN_LISTEN:
                return ChromeStatusInfo(True, f"Listening on port {port_num}", port_str)
    except (psutil.Error, OSError):
        pass

    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if "chrome" in name:
                return ChromeStatusInfo(False, f"Chrome running (debug port {port_num} not listening)", port_str)
    except (psutil.Error, OSError):
        pass

    return ChromeStatusInfo(False, f"Not connected (port {port_num})", port_str)


def _fmt_epoch(ts: float) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def load_execution_history(log_service: LogService, active_run_id: str = "", limit: int = 50) -> list[RunHistoryEntry]:
    """Build factual execution history from centralized JSONL execution logs."""
    try:
        entries = log_service.query(LogQuery(newest_first=False))
    except OSError:
        return []

    by_run: dict[str, list[LogEntry]] = {}
    for entry in entries:
        if entry.run_id and entry.category == "execution":
            by_run.setdefault(entry.run_id, []).append(entry)

    out: list[RunHistoryEntry] = []
    for run_id, rows in by_run.items():
        rows.sort(key=lambda e: e.ts_epoch)
        start_ts = rows[0].ts_epoch
        end_ts = rows[-1].ts_epoch

        mode = "Normal Worklist"
        submitted_deeds: set[str] = set()
        failed_deeds: set[str] = set()
        seen_deeds: set[str] = set()
        final_status = "Running" if run_id == active_run_id else "Completed"
        has_error = False

        for r in rows:
            if r.mode:
                mode = r.mode
            msg = r.message or ""
            low = msg.lower()
            if "processing mode:" in low:
                mode = msg.split(":", 1)[1].strip() or mode
            if r.deed:
                seen_deeds.add(r.deed)
            if "outcome=submitted" in low:
                if r.deed:
                    submitted_deeds.add(r.deed)
            elif "outcome=needs_review" in low or "outcome=failed" in low or ("failed:" in low and r.deed):
                if r.deed:
                    failed_deeds.add(r.deed)
            if r.level in ("ERROR", "CRITICAL"):
                has_error = True
            if "exited cleanly" in low or "finished" in low or "stopping after specific deed" in low:
                if run_id != active_run_id:
                    final_status = "Stopped / Completed"

        if run_id == active_run_id:
            final_status = "Running"
        elif has_error and not submitted_deeds:
            final_status = "Ended with Errors"
        elif failed_deeds and submitted_deeds:
            final_status = "Completed with Warnings"
        elif submitted_deeds:
            final_status = "Completed"

        total = len(seen_deeds) if seen_deeds else (len(submitted_deeds) + len(failed_deeds))
        out.append(
            RunHistoryEntry(
                run_id=run_id,
                start_time=_fmt_epoch(start_ts),
                end_time="-" if run_id == active_run_id else _fmt_epoch(end_ts),
                processing_mode=mode,
                total_deeds=total,
                successful_deeds=len(submitted_deeds),
                failed_deeds=len(failed_deeds),
                final_status=final_status,
                start_epoch=start_ts,
            )
        )

    out.sort(key=lambda r: r.start_epoch, reverse=True)
    return out[:limit]


def recent_activity_entries(log_service: LogService, limit: int = 12) -> list[LogEntry]:
    try:
        entries = log_service.query(LogQuery(newest_first=True))
    except OSError:
        return []
    return [e for e in entries if e.category in ("execution", "system")][:limit]


def last_successful_execution_time(log_service: LogService) -> str:
    try:
        entries = log_service.query(LogQuery(newest_first=True))
    except OSError:
        return "-"
    for e in entries:
        if e.category == "execution" and "outcome=submitted" in (e.message or "").lower():
            return _fmt_epoch(e.ts_epoch) if e.ts_epoch else (e.timestamp or "-")
    return "-"
