import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path

from automation_engine.state import volume_signature


class DeedLookupError(ValueError):
    """Raised when DEED_NO is invalid or cannot be resolved safely."""


@dataclass
class DeedHint:
    deed_no: str
    volume_signature: str
    worklist_record: dict
    preferred_status: str = ""
    existing_folder: Path | None = None


def parse_deed_no(raw_value: str | None) -> str | None:
    """Validate and normalize optional DEED_NO. Returns None if unset/empty."""
    text = (raw_value or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d+", text) or int(text) < 1:
        raise DeedLookupError(
            f"Invalid DEED_NO {raw_value!r}: must be a positive numeric deed number."
        )
    return text


def same_deed_no(a: str | None, b: str | None) -> bool:
    sa = (a or "").strip()
    sb = (b or "").strip()
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    if sa.isdigit() and sb.isdigit():
        return int(sa) == int(sb)
    return False


def _record_signature(record: dict) -> str:
    return volume_signature(
        record.get("registration_office", ""),
        record.get("volume_year", ""),
        record.get("volume_no", ""),
        record.get("book_no", ""),
    )


def find_deed_hint(
    deed_no: str,
    worklist_records: list[dict],
    out_dir: Path,
    returned_dir: Path,
) -> DeedHint | None:
    """Locate volume metadata for `deed_no` from existing downloads, state.json, or processing_report.csv."""
    by_sig = {_record_signature(rec): rec for rec in worklist_records}
    out_dir = Path(out_dir)
    returned_dir = Path(returned_dir)

    # 1. Check existing downloaded deed folder meta.json
    if out_dir.is_dir():
        for meta_path in sorted(out_dir.glob("deed_*/meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not same_deed_no(str(meta.get("doct_no") or ""), deed_no):
                continue
            row = meta.get("list_row")
            if isinstance(row, list) and len(row) >= 5:
                sig = volume_signature(row[1], row[2], row[3], row[4])
                if sig in by_sig:
                    return DeedHint(
                        deed_no=deed_no,
                        volume_signature=sig,
                        worklist_record=by_sig[sig],
                        preferred_status=str(meta.get("list_status") or "").strip().upper(),
                        existing_folder=meta_path.parent,
                    )

    # 2. Check downloads/state.json
    state_path = out_dir / "state.json"
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8-sig"))
            for key in data.get("deeds", {}):
                sig, _, d = str(key).rpartition("#")
                if same_deed_no(d, deed_no) and sig in by_sig:
                    return DeedHint(
                        deed_no=deed_no,
                        volume_signature=sig,
                        worklist_record=by_sig[sig],
                    )
        except (OSError, ValueError):
            pass

    # 3. Check returned_data/processing_report.csv
    report_path = returned_dir / "processing_report.csv"
    if report_path.is_file():
        try:
            with report_path.open("r", newline="", encoding="utf-8-sig", errors="replace") as fh:
                for row in csv.DictReader(fh):
                    if (row.get("record_type") or "").strip() != "deed":
                        continue
                    if same_deed_no(row.get("deed_no"), deed_no):
                        sig = (row.get("volume_signature") or "").strip()
                        if sig in by_sig:
                            return DeedHint(
                                deed_no=deed_no,
                                volume_signature=sig,
                                worklist_record=by_sig[sig],
                            )
        except (OSError, csv.Error):
            pass

    return None
