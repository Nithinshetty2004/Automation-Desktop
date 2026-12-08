import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from automation_engine.excel import thana, worklist

from .applog import AppLogger
from .files import (
    DEFAULT_BACKUP_LIMIT,
    atomic_replace_from_file,
    create_verified_backup,
    list_backups,
)

_VALIDATOR_LOCK = threading.Lock()


class ExcelKind(str, Enum):
    WORKLIST = "worklist"
    THANA = "thana"


TARGET_FILENAMES: dict[ExcelKind, str] = {
    ExcelKind.WORKLIST: "worklist.xlsx",
    ExcelKind.THANA: "THANA_NO.xlsx",
}


class ExcelValidationError(ValueError):
    """Raised when an Excel upload fails format or content validation."""


@dataclass
class ExcelValidationResult:
    kind: ExcelKind
    source_path: Path
    target_filename: str
    valid: bool
    row_count: int | None = None
    warnings: list[str] = field(default_factory=list)
    summary: str = ""
    error: str = ""


@dataclass
class ExcelFileInfo:
    kind: ExcelKind
    target_path: Path
    filename: str
    exists: bool
    size_bytes: int = 0
    modified_at: float = 0.0
    row_count: int | None = None
    status_note: str = ""

    @property
    def modified_display(self) -> str:
        if not self.exists or not self.modified_at:
            return "-"
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.modified_at))

    @property
    def size_display(self) -> str:
        if not self.exists:
            return "-"
        n = self.size_bytes
        if n < 1024:
            return f"{n} B"
        if n < 1024 * 1024:
            return f"{n / 1024:.1f} KB ({n:,} bytes)"
        return f"{n / (1024 * 1024):.2f} MB ({n:,} bytes)"


def _ensure_project_on_path() -> None:
    root = str(app_root())
    if root not in sys.path:
        sys.path.insert(0, root)


class ExcelService:
    """Validates, inspects, backs up, and atomically replaces worklist.xlsx and THANA_NO.xlsx."""

    def __init__(
        self,
        home: Path,
        backups_dir: Path | None = None,
        logger: AppLogger | None = None,
        backup_limit: int = DEFAULT_BACKUP_LIMIT,
    ):
        self.home = Path(home)
        self.backups_dir = Path(backups_dir) if backups_dir else self.home / "backups"
        self.logger = logger
        self.backup_limit = backup_limit

    def target_path(self, kind: ExcelKind) -> Path:
        kind = ExcelKind(kind)
        return self.home / TARGET_FILENAMES[kind]

    def staging_dir(self) -> Path:
        return self.backups_dir / ".staging"

    def validate_file(self, kind: ExcelKind, source_path: Path) -> ExcelValidationResult:
        """Validate `source_path` as `kind` without modifying any existing project files."""
        kind = ExcelKind(kind)
        source = Path(source_path)
        target_name = TARGET_FILENAMES[kind]

        if not source.is_file():
            return ExcelValidationResult(
                kind=kind, source_path=source, target_filename=target_name,
                valid=False, error=f"File not found: {source}",
            )

        if source.suffix.lower() != ".xlsx":
            return ExcelValidationResult(
                kind=kind, source_path=source, target_filename=target_name,
                valid=False,
                error=f"Unsupported file type '{source.suffix or '(none)'}'. Only .xlsx files are supported.",
            )

        if kind == ExcelKind.WORKLIST:
            return self._validate_worklist(source, target_name)
        return self._validate_thana(source, target_name)

    def _validate_worklist(self, source: Path, target_name: str) -> ExcelValidationResult:

        logs: list[str] = []
        with _VALIDATOR_LOCK:
            orig_log = worklist.log
            worklist.log = logs.append
            try:
                records = worklist.load_worklist(file_path=source)
            except worklist.WorklistError as exc:
                return ExcelValidationResult(
                    kind=ExcelKind.WORKLIST, source_path=source, target_filename=target_name,
                    valid=False, error=str(exc),
                )
            except Exception as exc:
                return ExcelValidationResult(
                    kind=ExcelKind.WORKLIST, source_path=source, target_filename=target_name,
                    valid=False, error=f"Could not read Excel workbook: {exc}",
                )
            finally:
                worklist.log = orig_log

        warnings = [m for m in logs if m.startswith(("WARNING:", "NOTE:"))]
        return ExcelValidationResult(
            kind=ExcelKind.WORKLIST,
            source_path=source,
            target_filename=target_name,
            valid=True,
            row_count=len(records),
            warnings=warnings,
            summary=f"Valid worklist: {len(records)} volume record(s).",
        )

    def _validate_thana(self, source: Path, target_name: str) -> ExcelValidationResult:

        logs: list[str] = []
        with _VALIDATOR_LOCK:
            orig_file = thana.THANA_FILE
            orig_sheet = thana.THANA_SHEET
            orig_log = thana.log
            orig_loaded = thana._loaded
            orig_by_key = dict(thana._by_key)
            orig_by_village = dict(thana._by_village)
            orig_villages_by_sro = dict(thana._villages_by_sro)
            orig_rows_by_sro = dict(thana._village_rows_by_sro)
            orig_sros = set(thana._sros)

            thana.THANA_FILE = source
            thana.THANA_SHEET = None
            thana.log = logs.append
            try:
                thana.load()
                row_count = sum(len(rows) for rows in thana._village_rows_by_sro.values())
                sro_count = len(thana._sros)
            except StopIteration:
                return ExcelValidationResult(
                    kind=ExcelKind.THANA, source_path=source, target_filename=target_name,
                    valid=False, error="The Excel worksheet is empty.",
                )
            except Exception as exc:
                return ExcelValidationResult(
                    kind=ExcelKind.THANA, source_path=source, target_filename=target_name,
                    valid=False, error=str(exc),
                )
            finally:
                thana.THANA_FILE = orig_file
                thana.THANA_SHEET = orig_sheet
                thana.log = orig_log
                thana._loaded = orig_loaded
                thana._by_key.clear(); thana._by_key.update(orig_by_key)
                thana._by_village.clear(); thana._by_village.update(orig_by_village)
                thana._villages_by_sro.clear(); thana._villages_by_sro.update(orig_villages_by_sro)
                thana._village_rows_by_sro.clear(); thana._village_rows_by_sro.update(orig_rows_by_sro)
                thana._sros.clear(); thana._sros.update(orig_sros)

        if row_count <= 0:
            return ExcelValidationResult(
                kind=ExcelKind.THANA, source_path=source, target_filename=target_name,
                valid=False,
                error="No valid Thana rows found (SRO Name, Circle Name, Thana No, and Village Name are required).",
            )

        summary = logs[-1] if logs else f"Valid Thana data: {row_count} row(s), {sro_count} SRO(s)."
        # Extract concise summary without internal filename if needed
        m = re.search(r"(\d+ rows, \d+ keys.*)", summary)
        clean_summary = f"Valid Thana data: {m.group(1)}" if m else summary
        return ExcelValidationResult(
            kind=ExcelKind.THANA,
            source_path=source,
            target_filename=target_name,
            valid=True,
            row_count=row_count,
            summary=clean_summary,
        )

    def inspect_current(self, kind: ExcelKind) -> ExcelFileInfo:
        """Inspect current target file metadata and row count reliably."""
        kind = ExcelKind(kind)
        target = self.target_path(kind)
        if not target.is_file():
            return ExcelFileInfo(
                kind=kind, target_path=target, filename=target.name,
                exists=False, status_note="File not present.",
            )
        st = target.stat()
        validation = self.validate_file(kind, target)
        return ExcelFileInfo(
            kind=kind,
            target_path=target,
            filename=target.name,
            exists=True,
            size_bytes=st.st_size,
            modified_at=st.st_mtime,
            row_count=validation.row_count if validation.valid else None,
            status_note=validation.summary if validation.valid else f"Validation warning: {validation.error}",
        )

    def stage_upload(self, kind: ExcelKind, source_path: Path) -> tuple[Path, ExcelValidationResult]:
        """Validate `source_path` and copy it to a staging file so it cannot vanish before restart."""
        result = self.validate_file(kind, source_path)
        if not result.valid:
            raise ExcelValidationError(result.error)
        stage_dir = self.staging_dir()
        stage_dir.mkdir(parents=True, exist_ok=True)
        staged = stage_dir / f"{TARGET_FILENAMES[kind]}.{uuid.uuid4().hex}.staged.xlsx"
        atomic_replace_from_file(source_path, staged)
        return staged, result

    def replace_now(self, kind: ExcelKind, source_path: Path) -> tuple[Path | None, Path, ExcelValidationResult]:
        """Validate `source_path`, back up existing target, verify backup, and atomically replace."""
        kind = ExcelKind(kind)
        result = self.validate_file(kind, source_path)
        if not result.valid:
            raise ExcelValidationError(result.error)

        target = self.target_path(kind)
        backup_path = create_verified_backup(
            target, self.backups_dir, keep=self.backup_limit,
        )
        atomic_replace_from_file(source_path, target)
        if self.logger:
            self.logger.info(
                f"Replaced {target.name} from {Path(source_path).name} "
                f"(rows={result.row_count}); backup={backup_path.name if backup_path else 'none'}"
            )
        return backup_path, target, result

    def list_excel_backups(self) -> list[dict]:
        """Return backup metadata entries for worklist.xlsx and THANA_NO.xlsx sorted newest-first."""
        out: list[dict] = []
        for kind in (ExcelKind.WORKLIST, ExcelKind.THANA):
            target = self.target_path(kind)
            for bp in list_backups(target, self.backups_dir):
                try:
                    st = bp.stat()
                    out.append({
                        "kind": kind,
                        "target_name": target.name,
                        "path": bp,
                        "filename": bp.name,
                        "size_bytes": st.st_size,
                        "created_at": st.st_mtime,
                        "created_display": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                    })
                except OSError:
                    continue
        out.sort(key=lambda item: item["created_at"], reverse=True)
        return out
