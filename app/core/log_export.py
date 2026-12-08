import csv
import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .applog import LogEntry

EXPORT_COLUMNS = [
    "timestamp",
    "level",
    "category",
    "system_id",
    "run_id",
    "volume",
    "deed",
    "step",
    "mode",
    "message",
]


@dataclass
class ExportResult:
    path: Path
    count: int
    format: str


def default_export_filename(start_dt: datetime | None, end_dt: datetime | None, fmt: str = "csv") -> str:
    fmt = fmt.lower().lstrip(".")
    s = start_dt.strftime("%Y-%m-%d") if start_dt else "all"
    e = end_dt.strftime("%Y-%m-%d") if end_dt else "latest"
    return f"Automation_Logs_{s}_{e}.{fmt}"


def export_logs(entries: list[LogEntry], dest_path: Path, fmt: str | None = None) -> ExportResult:
    """Write `entries` to `dest_path` as CSV or JSONL atomically without altering source logs."""
    dest = Path(dest_path)
    chosen = (fmt or dest.suffix.lstrip(".") or "csv").strip().lower()
    if chosen not in ("csv", "jsonl"):
        raise ValueError(f"Unsupported export format: {chosen!r} (expected 'csv' or 'jsonl')")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        if chosen == "csv":
            with tmp.open("w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                writer.writerow(EXPORT_COLUMNS)
                for entry in entries:
                    writer.writerow([
                        entry.timestamp,
                        entry.level,
                        entry.category,
                        entry.system_id,
                        entry.run_id,
                        entry.volume,
                        entry.deed,
                        entry.step,
                        entry.mode,
                        entry.message,
                    ])
                fh.flush()
                os.fsync(fh.fileno())
        else:
            with tmp.open("w", encoding="utf-8") as fh:
                for entry in entries:
                    fh.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return ExportResult(path=dest, count=len(entries), format=chosen)
