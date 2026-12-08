from __future__ import annotations

import filecmp
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .filesystem import is_reparse_or_symlink
from .paths import app_root, default_user_data_dir, is_frozen

APP_FOLDER_MODE = "app_folder"
DEFAULT_FOLDER_MODE = "default_folder"
DATA_LOCATION_FILE = "automation-data-location.json"


@dataclass(frozen=True)
class DataMigrationResult:
    copied_files: int = 0
    preserved_conflicts: int = 0


class DataLocationService:
    """Selects and safely migrates runtime data between the app and default folders."""

    def __init__(self, install_dir: Path | None = None):
        self.install_dir = Path(install_dir or app_root()).resolve()
        self.config_path = self.install_dir / DATA_LOCATION_FILE
        self.last_migration_result = DataMigrationResult()

    def load_mode(self) -> str:
        if not self.config_path.is_file():
            return APP_FOLDER_MODE
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OSError(f"Could not read data location settings: {exc}") from exc
        mode = config.get("mode") if isinstance(config, dict) else None
        if mode not in (APP_FOLDER_MODE, DEFAULT_FOLDER_MODE):
            raise OSError("Data location settings contain an unsupported storage option.")
        return mode

    def home_for_mode(self, mode: str) -> Path:
        if mode == APP_FOLDER_MODE:
            return self.install_dir / "data"
        if mode == DEFAULT_FOLDER_MODE:
            return default_user_data_dir()
        raise ValueError(f"Unsupported data location mode: {mode}")

    @property
    def current_home(self) -> Path:
        return self.home_for_mode(self.load_mode())

    def initialize(self) -> Path:
        if not is_frozen():
            return self.home_for_mode(APP_FOLDER_MODE)
        if self.config_path.is_file():
            return self.current_home

        target = self.home_for_mode(APP_FOLDER_MODE)
        legacy_home = default_user_data_dir()
        data_result = self._copy_data(legacy_home, target)
        previous_updates = self._copy_data(
            legacy_home.parent / "updates",
            target / "updates",
        )
        updates_result = self._copy_data(legacy_home / "updates", target / "updates")
        self.last_migration_result = DataMigrationResult(
            copied_files=data_result.copied_files + previous_updates.copied_files + updates_result.copied_files,
            preserved_conflicts=(
                data_result.preserved_conflicts
                + previous_updates.preserved_conflicts
                + updates_result.preserved_conflicts
            ),
        )
        self._save_mode(APP_FOLDER_MODE)
        return target

    def change_mode(self, mode: str, current_home: Path) -> tuple[Path, DataMigrationResult]:
        target = self.home_for_mode(mode)
        source = Path(current_home).absolute()
        target = target.absolute()
        if source == target:
            self._save_mode(mode)
            return target, DataMigrationResult()

        copied = self._copy_data(source, target)
        source_updates = source / "updates"
        target_updates = target / "updates"
        updates_copied = self._copy_data(source_updates, target_updates)
        self._save_mode(mode)
        return target, DataMigrationResult(
            copied_files=copied.copied_files + updates_copied.copied_files,
            preserved_conflicts=copied.preserved_conflicts + updates_copied.preserved_conflicts,
        )

    def _save_mode(self, mode: str) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.config_path.with_name(f".{self.config_path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps({"mode": mode}, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, self.config_path)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _copy_data(source: Path, target: Path) -> DataMigrationResult:
        source = Path(source).absolute()
        target = Path(target).absolute()
        if is_reparse_or_symlink(source):
            raise OSError(f"Cannot migrate data through a symbolic link or junction: {source}")
        if is_reparse_or_symlink(target):
            raise OSError(f"Cannot migrate data into a symbolic link or junction: {target}")
        if source == target or not source.is_dir():
            return DataMigrationResult()

        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{time.time_ns() % 1_000_000_000:09d}"
        conflict_root = target / "migration-backups" / stamp
        copied = 0
        conflicts = 0

        for item in sorted(source.rglob("*")):
            relative = item.relative_to(source)
            if relative.parts[0] == "migration-backups":
                continue
            if is_reparse_or_symlink(item):
                raise OSError(f"Data migration does not follow symbolic links: {item}")
            destination = target / relative
            if item.is_dir():
                if destination.exists() and not destination.is_dir():
                    raise OSError(f"Cannot merge data because a file blocks this folder: {destination}")
                destination.mkdir(parents=True, exist_ok=True)
                continue
            if not item.is_file() or item.name.endswith(".lock"):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if destination.is_file() and filecmp.cmp(item, destination, shallow=False):
                    continue
                backup = conflict_root / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, backup)
                conflicts += 1
                continue
            shutil.copy2(item, destination)
            if not filecmp.cmp(item, destination, shallow=False):
                raise OSError(f"Could not verify migrated data file: {destination}")
            copied += 1

        return DataMigrationResult(copied, conflicts)
