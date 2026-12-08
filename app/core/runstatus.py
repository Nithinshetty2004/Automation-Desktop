import csv
from collections import Counter

from .applog import LogService

COLUMNS = ["timestamp", "run_id", "volume", "deed", "step", "message"]


def latest_run_log(returned_dir):
    files = list(returned_dir.glob("run_log*.csv"))
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def latest_log_entry(logs_dir, returned_dir=None):
    """Newest execution/system log row from centralized JSONL logs, with legacy fallback."""
    try:
        entry = LogService(logs_dir).latest_execution_entry()
        if entry is not None:
            return {
                "timestamp": entry.timestamp,
                "run_id": entry.run_id,
                "volume": entry.volume,
                "deed": entry.deed,
                "step": entry.step,
                "message": entry.message,
                "level": entry.level,
                "mode": entry.mode,
            }
    except OSError:
        pass
    if returned_dir is not None:
        return last_log_row(returned_dir)
    return None


def last_log_row(returned_dir):
    """Newest row of run_log.csv (or its locked-file fallback) as a dict, or None."""
    try:
        path = latest_run_log(returned_dir)
        if path is None:
            return None
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - 8192))
            text = f.read().decode("utf-8", "replace")
        for line in reversed([x for x in text.splitlines() if x.strip()]):
            try:
                row = next(csv.reader([line]))
            except (csv.Error, StopIteration):
                continue
            if len(row) >= 6 and row[0].lstrip("\ufeff") != "timestamp":
                return dict(zip(COLUMNS, row[:6]))
    except OSError:
        pass
    return None


def report_counts(report_file):
    """Deed and volume outcome counts from processing_report.csv, or None when it cannot be read right now."""
    try:
        with report_file.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return {}, {}
    except (OSError, csv.Error, UnicodeDecodeError):
        return None  # locked (open in Excel?) or mid-write: the caller keeps the last good numbers
    deeds, vols = Counter(), Counter()
    for row in rows:
        status = (row.get("status") or "?").strip() or "?"
        kind = row.get("record_type")
        if kind == "deed":
            deeds[status] += 1
        elif kind == "volume":
            vols[status] += 1
    return dict(deeds), dict(vols)
