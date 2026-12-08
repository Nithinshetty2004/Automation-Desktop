import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .paths import APP_NAME, app_root, home_dir

DATA_SCHEMA_VERSION = 1
DEFAULT_VERSION = "1.0.0"
DEFAULT_BUILD_NUMBER = "1"
SCHEMA_MARKER_FILE = ".schema_version.json"


@dataclass(frozen=True)
class VersionInfo:
    app_name: str
    version: str
    build_number: str
    data_schema_version: int
    install_dir: Path
    data_dir: Path


def read_app_version(root: Path | None = None) -> str:
    base = Path(root) if root else app_root()
    version_file = base / "VERSION"
    if version_file.is_file():
        text = version_file.read_text(encoding="utf-8-sig").strip()
        if text:
            return text.splitlines()[0].strip()
    return DEFAULT_VERSION


def read_build_metadata(root: Path | None = None) -> dict:
    base = Path(root) if root else app_root()
    meta_file = base / "build_meta.json"
    if meta_file.is_file():
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def load_version_info(root: Path | None = None, home: Path | None = None) -> VersionInfo:
    base = Path(root) if root else app_root()
    data_dir = Path(home) if home else home_dir()
    meta = read_build_metadata(base)
    return VersionInfo(
        app_name=APP_NAME,
        version=str(meta.get("version") or read_app_version(base)),
        build_number=str(meta.get("build_number") or DEFAULT_BUILD_NUMBER),
        data_schema_version=DATA_SCHEMA_VERSION,
        install_dir=base,
        data_dir=data_dir,
    )


def get_update_metadata(root: Path | None = None, home: Path | None = None) -> dict:
    info = load_version_info(root=root, home=home)
    return {
        "app_name": info.app_name,
        "version": info.version,
        "build_number": info.build_number,
        "data_schema_version": info.data_schema_version,
        "install_dir": str(info.install_dir),
        "data_dir": str(info.data_dir),
    }


def _backup_existing_data(data_dir: Path, backup_root: Path) -> list[tuple[Path, Path]]:
    """Back up critical user configuration/state files before applying a schema migration."""
    targets = [
        data_dir / ".env",
        data_dir / "worklist.xlsx",
        data_dir / "THANA_NO.xlsx",
        data_dir / "returned_data" / "processing_report.csv",
        data_dir / "downloads" / "state.json",
    ]
    copied: list[tuple[Path, Path]] = []
    backup_root.mkdir(parents=True, exist_ok=True)
    for src in targets:
        if src.is_file():
            rel = src.relative_to(data_dir)
            dst = backup_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                raise IOError(f"Backup verification failed for {src}")
            copied.append((src, dst))
    return copied


def _restore_migration_backups(copied: list[tuple[Path, Path]]) -> None:
    for orig, bak in copied:
        if bak.is_file():
            orig.parent.mkdir(parents=True, exist_ok=True)
            tmp = orig.with_name(f".{orig.name}.rollback.tmp")
            shutil.copy2(bak, tmp)
            os.replace(tmp, orig)


def ensure_data_schema_compatible(
    data_dir: Path | None = None,
    backups_dir: Path | None = None,
    migrators: dict[int, callable] | None = None,
    logger=None,
) -> int:
    """Validate and record user data schema version, running safe reversible migrations if needed."""
    home = Path(data_dir) if data_dir else home_dir()
    home.mkdir(parents=True, exist_ok=True)
    marker = home / SCHEMA_MARKER_FILE
    bak_base = Path(backups_dir) if backups_dir else (home / "backups")

    recorded_version = None
    if marker.is_file():
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("schema_version"), int):
                recorded_version = payload["schema_version"]
        except (OSError, ValueError):
            recorded_version = None

    if recorded_version is None:
        # Existing pre-D4 data or fresh install: record schema v1 non-destructively without altering data.
        _write_schema_marker(marker, DATA_SCHEMA_VERSION, load_version_info(home=home).version)
        return DATA_SCHEMA_VERSION

    if recorded_version == DATA_SCHEMA_VERSION:
        return recorded_version

    if recorded_version > DATA_SCHEMA_VERSION:
        if logger:
            logger.warning(
                f"User data schema v{recorded_version} is newer than app schema v{DATA_SCHEMA_VERSION}; preserving data."
            )
        return recorded_version

    # Perform step-by-step migration with backup & rollback
    snap_dir = bak_base / f"schema_v{recorded_version}_to_v{DATA_SCHEMA_VERSION}_{time.strftime('%Y%m%d_%H%M%S')}"
    copied = _backup_existing_data(home, snap_dir)
    steps = migrators or {}
    try:
        for ver in range(recorded_version + 1, DATA_SCHEMA_VERSION + 1):
            fn = steps.get(ver)
            if fn is not None:
                fn(home)
        _write_schema_marker(marker, DATA_SCHEMA_VERSION, load_version_info(home=home).version)
        if logger:
            logger.info(
                f"Migrated user data schema from v{recorded_version} to v{DATA_SCHEMA_VERSION} "
                f"(backup: {snap_dir.name})"
            )
        return DATA_SCHEMA_VERSION
    except Exception as exc:
        _restore_migration_backups(copied)
        if logger:
            logger.error(f"Data schema migration failed and rolled back cleanly: {exc}")
        raise


def _write_schema_marker(marker: Path, schema_version: int, app_version: str) -> None:
    payload = {
        "schema_version": schema_version,
        "app_version": app_version,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = marker.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, marker)
