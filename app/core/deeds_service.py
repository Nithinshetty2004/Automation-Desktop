import csv
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .applog import LogEntry, LogQuery, LogService, parse_timestamp


@dataclass
class DeedRecord:
    record_type: str
    volume_signature: str
    deed_no: str
    status: str
    detail: str
    updated_at: str
    updated_epoch: float | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.record_type, self.volume_signature, self.deed_no)


@dataclass
class DeedFilter:
    deed_search: str = ""
    volume_search: str = ""
    status: str = ""
    record_type: str = ""
    start_date: date | None = None
    end_date: date | None = None


@dataclass
class DeedsSnapshot:
    records: list[DeedRecord] = field(default_factory=list)
    total_count: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    statuses: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    stale: bool = False
    warning: str = ""
    signature: tuple[bool, int, int] = (False, 0, 0)


def _parse_report_epoch(text: str) -> float | None:
    return parse_timestamp(text)


class DeedsService:
    """Loads, caches, filters, and preserves deed/volume records from processing_report.csv."""

    def __init__(
        self,
        report_file: Path,
        returned_dir: Path | None = None,
        log_service: LogService | None = None,
        preserve_history: bool = True,
    ):
        self.report_file = Path(report_file)
        self.returned_dir = Path(returned_dir) if returned_dir else self.report_file.parent
        self.history_file = self.returned_dir / ".deeds_history.json"
        self.log_service = log_service
        self.preserve_history = preserve_history
        self._last_records: list[DeedRecord] = []

    def report_signature(self) -> tuple[bool, int, int]:
        try:
            if not self.report_file.is_file():
                return (False, 0, 0)
            st = self.report_file.stat()
            return (True, st.st_mtime_ns, st.st_size)
        except OSError:
            return (False, 0, 0)

    def _load_history(self) -> dict[str, DeedRecord]:
        if not self.preserve_history or not self.history_file.is_file():
            return {}
        try:
            raw = json.loads(self.history_file.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return {}
            out: dict[str, DeedRecord] = {}
            for item in raw:
                if not isinstance(item, dict):
                    continue
                rec = DeedRecord(
                    record_type=str(item.get("record_type") or ""),
                    volume_signature=str(item.get("volume_signature") or ""),
                    deed_no=str(item.get("deed_no") or ""),
                    status=str(item.get("status") or ""),
                    detail=str(item.get("detail") or ""),
                    updated_at=str(item.get("updated_at") or ""),
                    updated_epoch=item.get("updated_epoch"),
                )
                out["|".join(rec.key)] = rec
            return out
        except (OSError, ValueError):
            return {}

    def _save_history(self, merged: dict[str, DeedRecord]) -> None:
        if not self.preserve_history or not merged:
            return
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            payload = [
                {
                    "record_type": r.record_type,
                    "volume_signature": r.volume_signature,
                    "deed_no": r.deed_no,
                    "status": r.status,
                    "detail": r.detail,
                    "updated_at": r.updated_at,
                    "updated_epoch": r.updated_epoch,
                }
                for r in merged.values()
            ]
            tmp = self.history_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.history_file)
        except OSError:
            pass

    def load(self) -> DeedsSnapshot:
        sig = self.report_signature()
        current_rows: list[DeedRecord] = []
        warning = ""
        stale = False

        if self.report_file.exists():
            try:
                with self.report_file.open("r", newline="", encoding="utf-8-sig", errors="replace") as fh:
                    reader = csv.DictReader(fh)
                    for row in reader:
                        if not isinstance(row, dict):
                            continue
                        rtype = (row.get("record_type") or "").strip()
                        vol = (row.get("volume_signature") or "").strip()
                        deed = (row.get("deed_no") or "").strip()
                        status = (row.get("status") or "").strip()
                        detail = (row.get("detail") or "").strip()
                        updated = (row.get("updated_at") or "").strip()
                        if rtype not in ("deed", "volume") or not vol or not status:
                            continue
                        current_rows.append(DeedRecord(
                            record_type=rtype,
                            volume_signature=vol,
                            deed_no=deed,
                            status=status,
                            detail=detail,
                            updated_at=updated,
                            updated_epoch=_parse_report_epoch(updated),
                        ))
            except (OSError, csv.Error, UnicodeDecodeError) as exc:
                stale = True
                warning = f"Could not read {self.report_file.name} ({exc}); showing last good data."
                records = list(self._last_records)
                return self._build_snapshot(records, stale=stale, warning=warning, signature=sig)

        merged = self._load_history()
        for rec in current_rows:
            merged["|".join(rec.key)] = rec
        if current_rows:
            self._save_history(merged)
        records = list(merged.values()) if merged else current_rows
        records.sort(key=lambda r: (r.updated_epoch or 0.0, r.volume_signature, r.deed_no), reverse=True)
        self._last_records = list(records)
        return self._build_snapshot(records, stale=False, warning=warning, signature=sig)

    @staticmethod
    def _build_snapshot(
        records: list[DeedRecord],
        stale: bool = False,
        warning: str = "",
        signature: tuple[bool, int, int] = (False, 0, 0),
    ) -> DeedsSnapshot:
        counts = Counter(r.status for r in records)
        statuses = sorted({r.status for r in records if r.status})
        types = sorted({r.record_type for r in records if r.record_type})
        return DeedsSnapshot(
            records=records,
            total_count=len(records),
            status_counts=dict(counts),
            statuses=statuses,
            types=types,
            stale=stale,
            warning=warning,
            signature=signature,
        )

    @staticmethod
    def filter_records(records: list[DeedRecord], flt: DeedFilter | None = None) -> DeedsSnapshot:
        flt = flt or DeedFilter()
        deed_q = flt.deed_search.strip().casefold()
        vol_q = flt.volume_search.strip().casefold()
        status_q = flt.status.strip()
        type_q = flt.record_type.strip()

        start_ts = (
            datetime.combine(flt.start_date, datetime.min.time()).astimezone().timestamp()
            if flt.start_date
            else None
        )
        end_ts = (
            datetime.combine(flt.end_date, datetime.max.time()).astimezone().timestamp()
            if flt.end_date
            else None
        )

        matched: list[DeedRecord] = []
        for rec in records:
            if deed_q and deed_q not in rec.deed_no.casefold():
                continue
            if vol_q and vol_q not in rec.volume_signature.casefold():
                continue
            if status_q and status_q.lower() != "all" and rec.status != status_q:
                continue
            if type_q and type_q.lower() != "all" and rec.record_type != type_q:
                continue
            if start_ts is not None:
                if rec.updated_epoch is None or rec.updated_epoch < start_ts:
                    continue
            if end_ts is not None:
                if rec.updated_epoch is None or rec.updated_epoch > end_ts:
                    continue
            matched.append(rec)

        return DeedsService._build_snapshot(matched)

    def logs_for_record(self, record: DeedRecord) -> list[LogEntry]:
        if self.log_service is None:
            return []
        if record.deed_no:
            return self.log_service.query(LogQuery(deed=record.deed_no))
        if record.volume_signature:
            return self.log_service.query(LogQuery(volume=record.volume_signature))
        return []
