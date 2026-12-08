import csv
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from dotenv import dotenv_values

SEVERITIES = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_SEVERITY_RANK = {name: i for i, name in enumerate(SEVERITIES)}
_WRITE_LOCK = threading.Lock()
_MIGRATE_MARKER = ".legacy_runlog_migrated.json"

_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|api[_-]?key|secret|token|cookie|access[_-]?code|access[_-]?key|authorization)\b"
    r"(\s*[:=]\s*)"
    r"(['\"]?[^\s,;'\"]+['\"]?)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-+/=]+)")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b")
_SECRET_KEY_NAME_RE = re.compile(r"(PASSWORD|API_KEY|SECRET|TOKEN|PRIVATE_KEY|ACCESS_KEY|COOKIE)", re.I)


def normalize_severity(level: str | None) -> str:
    txt = (level or "INFO").strip().upper()
    if txt == "WARN":
        return "WARNING"
    if txt in _SEVERITY_RANK:
        return txt
    return "INFO"


def infer_severity(message: str) -> str:
    up = str(message or "").lstrip().upper()
    if up.startswith("CRITICAL:") or up.startswith("FATAL:"):
        return "CRITICAL"
    if up.startswith("ERROR:") or " FAILED:" in up or up.startswith("DEED ") and "FAILED:" in up:
        return "ERROR"
    if up.startswith("WARNING:") or up.startswith("WARN:"):
        return "WARNING"
    if up.startswith("DEBUG:"):
        return "DEBUG"
    return "INFO"


def load_env_secret_values(env_path: Path | None) -> list[str]:
    if not env_path or not Path(env_path).is_file():
        return []
    try:
        vals = dotenv_values(env_path)
    except Exception:
        return []
    secrets = []
    for k, v in vals.items():
        if v and len(v) >= 4 and _SECRET_KEY_NAME_RE.search(k):
            secrets.append(v)
    return secrets


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact passwords, API keys, tokens, cookies, and access codes from log messages."""
    out = str(text or "")
    for secret in extra_secrets:
        if secret and len(secret) >= 4 and secret in out:
            out = out.replace(secret, "[REDACTED]")
    out = _SECRET_KV_RE.sub(r"\1\2[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _GOOGLE_KEY_RE.sub("[REDACTED]", out)
    return out


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _format_iso(ts_epoch: float) -> tuple[str, str]:
    dt = datetime.fromtimestamp(ts_epoch, tz=_local_tz())
    return dt.isoformat(timespec="seconds"), dt.strftime("%Y-%m-%d")


def parse_timestamp(value: str | float | int | None) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lstrip("\ufeff")
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_local_tz())
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=_local_tz())
            return dt.timestamp()
        except ValueError:
            continue
    return None


@dataclass
class LogEntry:
    timestamp: str
    ts_epoch: float
    level: str
    category: str
    message: str
    system_id: str = ""
    run_id: str = ""
    volume: str = ""
    deed: str = ""
    step: str = ""
    mode: str = ""
    source_file: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = {
            "timestamp": self.timestamp,
            "ts_epoch": self.ts_epoch,
            "level": self.level,
            "category": self.category,
            "system_id": self.system_id,
            "run_id": self.run_id,
            "volume": self.volume,
            "deed": self.deed,
            "step": self.step,
            "mode": self.mode,
            "message": self.message,
        }
        if self.extra:
            data["extra"] = self.extra
        return data

    @classmethod
    def from_dict(cls, raw: dict, source_file: str = "") -> "LogEntry":
        ts_epoch = raw.get("ts_epoch")
        if ts_epoch is None:
            ts_epoch = parse_timestamp(raw.get("timestamp")) or 0.0
        ts_str = str(raw.get("timestamp") or "")
        if not ts_str and ts_epoch:
            ts_str, _ = _format_iso(float(ts_epoch))
        return cls(
            timestamp=ts_str,
            ts_epoch=float(ts_epoch),
            level=normalize_severity(raw.get("level")),
            category=str(raw.get("category") or "system"),
            message=str(raw.get("message") or ""),
            system_id=str(raw.get("system_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            volume=str(raw.get("volume") or ""),
            deed=str(raw.get("deed") or ""),
            step=str(raw.get("step") or ""),
            mode=str(raw.get("mode") or ""),
            source_file=source_file,
            extra=dict(raw.get("extra") or {}),
        )


@dataclass
class LogQuery:
    start_dt: datetime | None = None
    end_dt: datetime | None = None
    min_level: str | None = None
    levels: set[str] | None = None
    system_id: str = ""
    run_id: str = ""
    volume: str = ""
    deed: str = ""
    category: str = ""
    search: str = ""
    limit: int | None = None
    newest_first: bool = False


class LogService:
    """Centralized JSON Lines logger with date folders, filtering, secret redaction, and legacy migration."""

    def __init__(
        self,
        logs_dir: Path,
        env_path: Path | None = None,
        system_id: str = "",
    ):
        self.logs_dir = Path(logs_dir)
        self.env_path = Path(env_path) if env_path else (self.logs_dir.parent / ".env")
        self._default_system_id = system_id
        self._cached_secrets: list[str] = []
        self._secrets_sig: tuple[float, int] | None = None

    def _secrets(self) -> list[str]:
        try:
            if self.env_path.is_file():
                st = self.env_path.stat()
                sig = (st.st_mtime_ns, st.st_size)
                if sig != self._secrets_sig:
                    self._cached_secrets = load_env_secret_values(self.env_path)
                    self._secrets_sig = sig
                return self._cached_secrets
        except OSError:
            pass
        return self._cached_secrets

    def _current_system_id(self) -> str:
        if self._default_system_id:
            return self._default_system_id
        try:
            if self.env_path.is_file():
                return (dotenv_values(self.env_path).get("SYSTEM_ID") or "").strip()
        except Exception:
            pass
        return ""

    @staticmethod
    def target_filename(level: str, category: str) -> str:
        if level in ("ERROR", "CRITICAL"):
            return "errors.jsonl"
        if category == "execution":
            return "execution.jsonl"
        return "system.jsonl"

    def write(
        self,
        message: str,
        level: str = "INFO",
        category: str = "system",
        system_id: str | None = None,
        run_id: str = "",
        volume: str = "",
        deed: str = "",
        step: str = "",
        mode: str = "",
        ts_epoch: float | None = None,
        extra: dict | None = None,
    ) -> LogEntry:
        norm_level = normalize_severity(level)
        now = float(ts_epoch) if ts_epoch is not None else time.time()
        iso_ts, date_folder = _format_iso(now)
        secrets = self._secrets()
        clean_msg = redact_secrets(message, secrets)
        clean_extra = {
            k: redact_secrets(v, secrets) if isinstance(v, str) else v
            for k, v in (extra or {}).items()
        }
        sys_id = (system_id if system_id is not None else self._current_system_id()).strip()

        entry = LogEntry(
            timestamp=iso_ts,
            ts_epoch=now,
            level=norm_level,
            category=category or "system",
            message=clean_msg,
            system_id=sys_id,
            run_id=str(run_id or ""),
            volume=str(volume or ""),
            deed=str(deed or ""),
            step=str(step or ""),
            mode=str(mode or ""),
            extra=clean_extra,
        )

        filename = self.target_filename(norm_level, entry.category)
        target = self.logs_dir / date_folder / filename
        line = json.dumps(entry.to_dict(), ensure_ascii=False) + "\n"
        self._append_line(target, line)
        entry.source_file = str(target)
        return entry

    def _append_line(self, target: Path, line: str) -> None:
        with _WRITE_LOCK:
            target.parent.mkdir(parents=True, exist_ok=True)
            for attempt in range(3):
                try:
                    with target.open("a", encoding="utf-8") as fh:
                        fh.write(line)
                        fh.flush()
                    return
                except PermissionError:
                    time.sleep(0.02 * (attempt + 1))
                except OSError:
                    return
            # Locked by external reader: write to PID-scoped fallback file in same day folder
            fallback = target.with_name(f"{target.stem}_{os.getpid()}{target.suffix}")
            try:
                with fallback.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
            except OSError:
                pass

    def _candidate_files(self, start_dt: datetime | None, end_dt: datetime | None) -> list[Path]:
        if not self.logs_dir.is_dir():
            return []
        min_day = (start_dt.date() - timedelta(days=1)) if start_dt else None
        max_day = (end_dt.date() + timedelta(days=1)) if end_dt else None

        files: list[Path] = []
        for child in sorted(self.logs_dir.iterdir()):
            if child.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", child.name):
                try:
                    day = datetime.strptime(child.name, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if min_day and day < min_day:
                    continue
                if max_day and day > max_day:
                    continue
                files.extend(sorted(p for p in child.glob("*.jsonl") if p.is_file()))
            elif child.is_file() and child.suffix == ".jsonl":
                files.append(child)
        return files

    def query(self, q: LogQuery | None = None) -> list[LogEntry]:
        q = q or LogQuery()
        start_ts = q.start_dt.timestamp() if q.start_dt else None
        end_ts = q.end_dt.timestamp() if q.end_dt else None
        min_rank = _SEVERITY_RANK.get(normalize_severity(q.min_level), 0) if q.min_level else 0
        allowed_levels = {normalize_severity(lv) for lv in q.levels} if q.levels else None

        sys_f = q.system_id.strip().casefold()
        run_f = q.run_id.strip().casefold()
        vol_f = q.volume.strip().casefold()
        deed_f = q.deed.strip().casefold()
        cat_f = q.category.strip().casefold()
        search_f = q.search.strip().casefold()

        results: list[LogEntry] = []
        for path in self._candidate_files(q.start_dt, q.end_dt):
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        text = raw_line.strip()
                        if not text:
                            continue
                        try:
                            payload = json.loads(text)
                        except ValueError:
                            continue  # tolerate partial/corrupt crash lines
                        if not isinstance(payload, dict):
                            continue
                        entry = LogEntry.from_dict(payload, source_file=str(path))
                        if start_ts is not None and entry.ts_epoch < start_ts:
                            continue
                        if end_ts is not None and entry.ts_epoch > end_ts:
                            continue
                        if allowed_levels is not None and entry.level not in allowed_levels:
                            continue
                        if q.min_level and _SEVERITY_RANK.get(entry.level, 1) < min_rank:
                            continue
                        if sys_f and sys_f not in entry.system_id.casefold():
                            continue
                        if run_f and run_f not in entry.run_id.casefold():
                            continue
                        if vol_f and vol_f not in entry.volume.casefold():
                            continue
                        if deed_f and entry.deed.strip().casefold() != deed_f:
                            continue
                        if cat_f and entry.category.casefold() != cat_f:
                            continue
                        if search_f:
                            hay = f"{entry.message} {entry.step} {entry.volume} {entry.deed}".casefold()
                            if search_f not in hay:
                                continue
                        results.append(entry)
            except OSError:
                continue

        results.sort(key=lambda e: e.ts_epoch, reverse=q.newest_first)
        if q.limit is not None and q.limit > 0:
            return results[: q.limit]
        return results

    def latest_execution_entry(self) -> LogEntry | None:
        """Read only the tail of the newest log file instead of scanning all history."""
        if not self.logs_dir.is_dir():
            return None
        day_dirs = sorted(
            (p for p in self.logs_dir.iterdir() if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)),
            reverse=True,
        )
        for day_dir in day_dirs:
            for fname in ("execution.jsonl", "errors.jsonl", "system.jsonl"):
                candidate = day_dir / fname
                entry = self._tail_last_entry(candidate, category="execution" if fname == "execution.jsonl" else None)
                if entry is not None:
                    return entry
        return None

    @staticmethod
    def _tail_last_entry(path: Path, category: str | None = None) -> LogEntry | None:
        if not path.is_file():
            return None
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                fh.seek(max(0, size - 32768))
                text = fh.read().decode("utf-8", "replace")
            for raw_line in reversed(text.splitlines()):
                s = raw_line.strip()
                if not s:
                    continue
                try:
                    payload = json.loads(s)
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    entry = LogEntry.from_dict(payload, source_file=str(path))
                    if category and entry.category != category:
                        continue
                    return entry
        except OSError:
            pass
        return None

    def migrate_legacy_run_logs(self, returned_dir: Path) -> int:
        """Non-destructively import historical returned_data/run_log*.csv into centralized JSONL."""
        returned_dir = Path(returned_dir)
        if not returned_dir.is_dir():
            return 0
        csv_files = sorted(returned_dir.glob("run_log*.csv"))
        if not csv_files:
            return 0

        marker_path = self.logs_dir / _MIGRATE_MARKER
        with _WRITE_LOCK:
            try:
                migrated = json.loads(marker_path.read_text(encoding="utf-8")) if marker_path.is_file() else {}
                if not isinstance(migrated, dict):
                    migrated = {}
            except (OSError, ValueError):
                migrated = {}

            secrets = self._secrets()
            sys_id = self._current_system_id()
            batched_lines: dict[Path, list[str]] = {}
            imported_total = 0

            for csv_path in csv_files:
                try:
                    st = csv_path.stat()
                    sig = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
                    if migrated.get(csv_path.name) == sig:
                        continue
                    with csv_path.open("r", newline="", encoding="utf-8-sig", errors="replace") as fh:
                        reader = csv.reader(fh)
                        for row in reader:
                            if len(row) < 6:
                                continue
                            if row[0].lstrip("\ufeff").strip().lower() == "timestamp":
                                continue
                            ts_epoch = parse_timestamp(row[0]) or st.st_mtime
                            iso_ts, date_folder = _format_iso(ts_epoch)
                            msg = redact_secrets(row[5], secrets)
                            level = infer_severity(msg)
                            entry = LogEntry(
                                timestamp=iso_ts,
                                ts_epoch=ts_epoch,
                                level=level,
                                category="execution",
                                message=msg,
                                system_id=sys_id,
                                run_id=str(row[1] or ""),
                                volume=str(row[2] or ""),
                                deed=str(row[3] or ""),
                                step=str(row[4] or ""),
                                extra={"migrated_from": csv_path.name},
                            )
                            target = self.logs_dir / date_folder / self.target_filename(level, "execution")
                            batched_lines.setdefault(target, []).append(
                                json.dumps(entry.to_dict(), ensure_ascii=False) + "\n"
                            )
                            imported_total += 1
                    migrated[csv_path.name] = sig
                except OSError:
                    continue

            for target, lines in batched_lines.items():
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("a", encoding="utf-8") as fh:
                        fh.writelines(lines)
                        fh.flush()
                except OSError:
                    pass

            if imported_total or not marker_path.exists():
                try:
                    self.logs_dir.mkdir(parents=True, exist_ok=True)
                    tmp = marker_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(migrated, indent=2), encoding="utf-8")
                    os.replace(tmp, marker_path)
                except OSError:
                    pass
            return imported_total


class AppLogger:
    """Application logger writing to centralized JSONL logs and preserving logs/app.log."""

    def __init__(
        self,
        log_path: Path,
        logs_dir: Path | None = None,
        env_path: Path | None = None,
        system_id: str = "",
    ):
        self.log_path = Path(log_path)
        self.logs_dir = Path(logs_dir) if logs_dir else self.log_path.parent
        self.env_path = Path(env_path) if env_path else (self.logs_dir.parent / ".env")
        self.service = LogService(self.logs_dir, env_path=self.env_path, system_id=system_id)

    def log(
        self,
        message: str,
        level: str = "INFO",
        category: str = "system",
        system_id: str | None = None,
        run_id: str = "",
        volume: str = "",
        deed: str = "",
        step: str = "",
        mode: str = "",
        extra: dict | None = None,
    ) -> LogEntry:
        norm_level = normalize_severity(level)
        entry = self.service.write(
            message=message,
            level=norm_level,
            category=category,
            system_id=system_id,
            run_id=run_id,
            volume=volume,
            deed=deed,
            step=step,
            mode=mode,
            extra=extra,
        )
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry.ts_epoch))
        line = f"[{ts}] [{norm_level}] {entry.message}\n"
        with _WRITE_LOCK:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
            except OSError:
                pass
        return entry

    def debug(self, message: str, **kwargs) -> LogEntry:
        return self.log(message, level="DEBUG", **kwargs)

    def info(self, message: str, **kwargs) -> LogEntry:
        return self.log(message, level="INFO", **kwargs)

    def warning(self, message: str, **kwargs) -> LogEntry:
        return self.log(message, level="WARNING", **kwargs)

    def error(self, message: str, **kwargs) -> LogEntry:
        return self.log(message, level="ERROR", **kwargs)

    def critical(self, message: str, **kwargs) -> LogEntry:
        return self.log(message, level="CRITICAL", **kwargs)
