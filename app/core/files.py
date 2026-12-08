import hashlib
import os
import shutil
import time
import uuid
from pathlib import Path

DEFAULT_BACKUP_LIMIT = 10


class BackupError(RuntimeError):
    """Raised when creating or verifying a backup fails."""


def file_sha256(path: Path) -> str:
    """Compute the SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def file_signature(path: Path) -> tuple[bool, int, int, str]:
    """Return (exists, mtime_ns, size, sha256) for external modification checks."""
    target = Path(path)
    if not target.exists():
        return (False, 0, 0, "")
    st = target.stat()
    return (True, st.st_mtime_ns, st.st_size, file_sha256(target))


def _backup_prefix_and_suffix(target: Path) -> tuple[str, str]:
    target = Path(target)
    if target.name == ".env":
        return ".env.", ".bak"
    return f"{target.stem}.", target.suffix or ".bak"


def _timestamp_token() -> str:
    now = time.time()
    sec = time.strftime("%Y%m%d_%H%M%S", time.localtime(now))
    usec = int((now % 1) * 1_000_000)
    return f"{sec}_{usec:06d}"


def list_backups(target: Path, backups_dir: Path) -> list[Path]:
    """Return existing backups for `target` sorted newest-first."""
    backups_dir = Path(backups_dir)
    if not backups_dir.is_dir():
        return []
    prefix, suffix = _backup_prefix_and_suffix(target)
    matches = [
        p for p in backups_dir.iterdir()
        if p.is_file()
        and p.name.startswith(prefix)
        and p.name.endswith(suffix)
        and ".failed_" not in p.name
    ]
    matches.sort(key=lambda p: (p.name, p.stat().st_mtime_ns), reverse=True)
    return matches


def prune_backups(target: Path, backups_dir: Path, keep: int = DEFAULT_BACKUP_LIMIT) -> list[Path]:
    """Keep only the latest `keep` backups for `target` and remove older ones."""
    backups = list_backups(target, backups_dir)
    removed = []
    for old in backups[keep:]:
        try:
            old.unlink()
            removed.append(old)
        except OSError:
            pass
    return removed


def _copy_and_fsync(source: Path, dest: Path) -> None:
    with Path(source).open("rb") as src, Path(dest).open("wb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())


def create_verified_backup(
    target: Path,
    backups_dir: Path,
    keep: int = DEFAULT_BACKUP_LIMIT,
    tag: str | None = None,
) -> Path | None:
    """Create a timestamped backup of `target` in `backups_dir`, verify it, and prune old backups.

    Returns the backup Path, or None if `target` does not exist yet.
    Raises BackupError if backup creation or verification fails.
    """
    target = Path(target)
    if not target.exists():
        return None
    if not target.is_file():
        raise BackupError(f"Cannot back up non-file target: {target}")

    backups_dir = Path(backups_dir)
    prefix, suffix = _backup_prefix_and_suffix(target)
    token = _timestamp_token()
    mid = f"{tag}_{token}" if tag else token

    try:
        backups_dir.mkdir(parents=True, exist_ok=True)
        src_hash = file_sha256(target)
        src_size = target.stat().st_size

        backup_path = backups_dir / f"{prefix}{mid}{suffix}"
        counter = 1
        while backup_path.exists():
            backup_path = backups_dir / f"{prefix}{mid}_{counter}{suffix}"
            counter += 1

        tmp_backup = backups_dir / f".{backup_path.name}.{uuid.uuid4().hex}.tmp"
        try:
            _copy_and_fsync(target, tmp_backup)
            os.replace(tmp_backup, backup_path)
        finally:
            if tmp_backup.exists():
                tmp_backup.unlink(missing_ok=True)

        if not backup_path.is_file():
            raise BackupError(f"Backup verification failed: {backup_path} does not exist.")
        if backup_path.stat().st_size != src_size:
            raise BackupError(f"Backup size mismatch for {backup_path}.")
        if file_sha256(backup_path) != src_hash:
            raise BackupError(f"Backup checksum mismatch for {backup_path}.")
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(f"Failed to create backup for {target.name}: {exc}") from exc

    if tag is None:
        prune_backups(target, backups_dir, keep=keep)
    return backup_path


def atomic_write_text(target: Path, content: str, encoding: str = "utf-8") -> None:
    """Write text atomically to `target` via a same-directory temporary file."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding=encoding, newline="") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def atomic_replace_from_file(source: Path, target: Path) -> None:
    """Copy `source` into a temporary file alongside `target` and atomically replace `target`."""
    source = Path(source)
    target = Path(target)
    if not source.is_file():
        raise FileNotFoundError(f"Source file not found: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        _copy_and_fsync(source, tmp)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
