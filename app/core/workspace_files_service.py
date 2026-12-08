from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .access import AccessSession, Level
from .applog import AppLogger
from .filesystem import is_reparse_or_symlink


class WorkspaceFilesError(RuntimeError):
    """Base error for workspace file operations."""


class WorkspacePathSecurityError(WorkspaceFilesError):
    """Raised when an operation escapes the application root or crosses a reparse point."""


class WorkspaceAuthorizationError(WorkspaceFilesError):
    """Raised when the Master Access Key is not unlocked."""


@dataclass
class WorkspaceEntry:
    name: str
    rel_path: str
    full_path: Path
    is_dir: bool
    item_type: str
    size_bytes: int
    modified_at: float

    @property
    def modified_display(self) -> str:
        if not self.modified_at:
            return "-"
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.modified_at))

    @property
    def size_display(self) -> str:
        if self.is_dir:
            return "-"
        if self.size_bytes < 1024:
            return f"{self.size_bytes} B"
        if self.size_bytes < 1024 * 1024:
            return f"{self.size_bytes / 1024:.1f} KB"
        return f"{self.size_bytes / (1024 * 1024):.2f} MB"


@dataclass
class WorkspaceListResult:
    current_dir: Path
    rel_dir: str
    entries: list[WorkspaceEntry] = field(default_factory=list)
    error: str = ""


@dataclass
class WorkspaceDeleteSummary:
    item_count: int
    file_count: int
    folder_count: int
    total_bytes: int
    resolved_targets: list[Path] = field(default_factory=list)


@dataclass
class WorkspaceDeleteResult:
    deleted: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)
    total_files: int = 0
    total_bytes: int = 0


def _default_trash(path: str) -> None:
    from send2trash import send2trash

    send2trash(path)


def _default_open(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _default_reveal(path: Path) -> None:
    if sys.platform == "win32":
        subprocess.Popen(["explorer", str(path)])
    else:
        _default_open(path)


class WorkspaceFilesService:
    """Master-key-gated file manager confined to the application root."""

    def __init__(
        self,
        root: Path,
        access_session: AccessSession,
        logger: AppLogger | None = None,
        trash_fn=None,
        open_fn=None,
        reveal_fn=None,
    ):
        self.root = Path(root).resolve()
        self.access_session = access_session
        self.logger = logger
        self._trash_fn = trash_fn or _default_trash
        self._open_fn = open_fn or _default_open
        self._reveal_fn = reveal_fn or _default_reveal

    def _require_master(self) -> None:
        if not self.access_session.has(Level.MASTER):
            raise WorkspaceAuthorizationError("Workspace access requires the Master Access Key.")
        self.access_session.touch()

    def resolve_safe_path(self, target: str | Path | None = None, allow_root: bool = True) -> Path:
        root = self.root
        if target is None or str(target).strip() == "":
            if not allow_root:
                raise WorkspacePathSecurityError("The application root cannot be changed or deleted.")
            return root

        raw = Path(target)
        if any(part == ".." for part in raw.parts):
            raise WorkspacePathSecurityError(f"Path traversal ('..') is not allowed: {target}")
        candidate = raw if raw.is_absolute() else root / raw
        absolute = candidate.absolute()
        try:
            relative = absolute.relative_to(root)
        except ValueError as exc:
            raise WorkspacePathSecurityError(
                f"Access outside the application root is blocked: {target}"
            ) from exc

        current = root
        for part in relative.parts:
            current = current / part
            if current.exists() and is_reparse_or_symlink(current):
                raise WorkspacePathSecurityError(
                    f"Symlink or junction paths are blocked: {current.name}"
                )

        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise WorkspacePathSecurityError(f"Resolved path escapes the application root: {target}")
        if resolved == root and not allow_root:
            raise WorkspacePathSecurityError("The application root cannot be changed or deleted.")
        return resolved

    def list_directory(self, target: str | Path = "") -> WorkspaceListResult:
        self._require_master()
        try:
            current = self.resolve_safe_path(target, allow_root=True)
        except WorkspacePathSecurityError as exc:
            return WorkspaceListResult(self.root, "", error=str(exc))

        if not current.exists():
            return WorkspaceListResult(current, "", error=f"Directory does not exist: {current}")
        if not current.is_dir():
            return WorkspaceListResult(current, "", error=f"Not a directory: {current}")

        entries: list[WorkspaceEntry] = []
        errors: list[str] = []
        try:
            children = list(current.iterdir())
        except OSError as exc:
            return WorkspaceListResult(current, "", error=str(exc))

        for child in children:
            if is_reparse_or_symlink(child):
                continue
            try:
                stat = child.stat()
                is_dir = child.is_dir()
                rel_path = child.resolve().relative_to(self.root).as_posix()
                item_type = (
                    "Folder" if is_dir
                    else f"{child.suffix.lstrip('.').upper()} File" if child.suffix
                    else "File"
                )
                entries.append(WorkspaceEntry(
                    name=child.name,
                    rel_path=rel_path,
                    full_path=child.resolve(),
                    is_dir=is_dir,
                    item_type=item_type,
                    size_bytes=0 if is_dir else stat.st_size,
                    modified_at=stat.st_mtime,
                ))
            except OSError as exc:
                errors.append(f"{child.name}: {exc}")

        entries.sort(key=lambda entry: (not entry.is_dir, entry.name.casefold()))
        rel_dir = "" if current == self.root else current.relative_to(self.root).as_posix()
        self.access_session.touch()
        return WorkspaceListResult(current, rel_dir, entries, "; ".join(errors))

    def open_item(self, target: str | Path) -> Path:
        self._require_master()
        resolved = self.resolve_safe_path(target, allow_root=False)
        if not resolved.is_file():
            raise WorkspaceFilesError(f"Not a file: {resolved}")
        self._open_fn(resolved)
        self.access_session.touch()
        return resolved

    def reveal_in_explorer(self, target: str | Path = "") -> Path:
        self._require_master()
        resolved = self.resolve_safe_path(target, allow_root=True)
        if not resolved.exists():
            raise FileNotFoundError(f"Item not found: {resolved}")
        self._reveal_fn(resolved)
        self.access_session.touch()
        return resolved

    @staticmethod
    def _validate_name(name: str) -> str:
        value = str(name).strip()
        invalid = '<>:"/\\|?*'
        if (
            not value
            or value in {".", ".."}
            or any(ord(char) < 32 or char in invalid for char in value)
            or value.endswith((".", " "))
        ):
            raise WorkspacePathSecurityError("Enter a valid single file or folder name.")
        return value

    def create_file(self, parent: str | Path, name: str) -> Path:
        self._require_master()
        directory = self.resolve_safe_path(parent, allow_root=True)
        if not directory.is_dir():
            raise WorkspaceFilesError(f"Not a directory: {directory}")
        target = self.resolve_safe_path(directory.relative_to(self.root) / self._validate_name(name))
        with target.open("xb"):
            pass
        self._audit("create_file", target, "success")
        self.access_session.touch()
        return target

    def create_folder(self, parent: str | Path, name: str) -> Path:
        self._require_master()
        directory = self.resolve_safe_path(parent, allow_root=True)
        if not directory.is_dir():
            raise WorkspaceFilesError(f"Not a directory: {directory}")
        target = self.resolve_safe_path(directory.relative_to(self.root) / self._validate_name(name))
        target.mkdir()
        self._audit("create_folder", target, "success")
        self.access_session.touch()
        return target

    def rename_item(self, target: str | Path, new_name: str) -> Path:
        self._require_master()
        source = self.resolve_safe_path(target, allow_root=False)
        self._validate_tree(source)
        parent_rel = source.parent.relative_to(self.root)
        destination = self.resolve_safe_path(parent_rel / self._validate_name(new_name))
        if destination.exists():
            raise FileExistsError(f"An item named {destination.name} already exists.")
        source.rename(destination)
        self._audit("rename", destination, "success", source=source)
        self.access_session.touch()
        return destination

    def copy_item(self, target: str | Path, destination_dir: str | Path) -> Path:
        self._require_master()
        source = self.resolve_safe_path(target, allow_root=False)
        destination = self.resolve_safe_path(destination_dir, allow_root=True)
        self._validate_tree(source)
        if not destination.is_dir():
            raise WorkspaceFilesError(f"Not a destination directory: {destination}")
        if source.is_dir() and (destination == source or source in destination.parents):
            raise WorkspacePathSecurityError("A folder cannot be copied into itself or a child folder.")
        target_path = self.resolve_safe_path(destination.relative_to(self.root) / source.name)
        if target_path.exists():
            raise FileExistsError(f"An item named {target_path.name} already exists.")
        if source.is_dir():
            shutil.copytree(source, target_path, copy_function=shutil.copy2)
        else:
            shutil.copy2(source, target_path)
        self._audit("copy", target_path, "success", source=source)
        self.access_session.touch()
        return target_path

    def move_item(self, target: str | Path, destination_dir: str | Path) -> Path:
        self._require_master()
        source = self.resolve_safe_path(target, allow_root=False)
        destination = self.resolve_safe_path(destination_dir, allow_root=True)
        self._validate_tree(source)
        if not destination.is_dir():
            raise WorkspaceFilesError(f"Not a destination directory: {destination}")
        if source.is_dir() and (destination == source or source in destination.parents):
            raise WorkspacePathSecurityError("A folder cannot be moved into itself or a child folder.")
        target_path = self.resolve_safe_path(destination.relative_to(self.root) / source.name)
        if target_path.exists():
            raise FileExistsError(f"An item named {target_path.name} already exists.")
        source.rename(target_path)
        self._audit("move", target_path, "success", source=source)
        self.access_session.touch()
        return target_path

    def summarize_targets(self, targets: list[str | Path]) -> WorkspaceDeleteSummary:
        self._require_master()
        resolved: list[Path] = []
        seen: set[Path] = set()
        file_count = folder_count = total_bytes = 0
        for target in targets:
            path = self.resolve_safe_path(target, allow_root=False)
            if not path.exists():
                raise FileNotFoundError(f"Selected item no longer exists: {path}")
            if path in seen:
                continue
            seen.add(path)
            self._validate_tree(path)
            resolved.append(path)
            if path.is_file():
                file_count += 1
                total_bytes += path.stat().st_size
            else:
                folder_count += 1
                for dirpath, _dirnames, filenames in os.walk(path, onerror=self._raise_walk_error):
                    for filename in filenames:
                        file_path = Path(dirpath) / filename
                        file_count += 1
                        total_bytes += file_path.stat().st_size
        return WorkspaceDeleteSummary(len(resolved), file_count, folder_count, total_bytes, resolved)

    @staticmethod
    def _raise_walk_error(error: OSError) -> None:
        raise error

    def _validate_tree(self, path: Path) -> None:
        if is_reparse_or_symlink(path):
            raise WorkspacePathSecurityError(f"Symlink or junction paths are blocked: {path.name}")
        if not path.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(path, onerror=self._raise_walk_error):
            current = Path(dirpath)
            if is_reparse_or_symlink(current):
                raise WorkspacePathSecurityError(f"Symlink or junction paths are blocked: {current.name}")
            for name in dirnames + filenames:
                child = current / name
                if is_reparse_or_symlink(child):
                    raise WorkspacePathSecurityError(
                        f"Symlink or junction paths are blocked: {child.name}"
                    )

    def delete_items(self, targets: list[str | Path]) -> WorkspaceDeleteResult:
        summary = self.summarize_targets(targets)
        result = WorkspaceDeleteResult(
            total_files=summary.file_count,
            total_bytes=summary.total_bytes,
        )
        for path in summary.resolved_targets:
            try:
                self._trash_fn(str(path))
                result.deleted.append(path)
                self._audit("delete", path, "success")
            except Exception as exc:
                result.failed.append((path, str(exc)))
                self._audit("delete", path, "failure", error=str(exc), level="ERROR")
        self.access_session.touch()
        return result

    def _audit(
        self,
        action: str,
        path: Path,
        outcome: str,
        source: Path | None = None,
        error: str = "",
        level: str = "INFO",
    ) -> None:
        if self.logger is None:
            return
        relative = path.relative_to(self.root).as_posix()
        message = f"Workspace file {action} [{outcome}]: path={relative} access_level=MASTER"
        extra = {"action": action, "path": relative, "access_level": "MASTER", "outcome": outcome}
        if source is not None:
            extra["source"] = source.relative_to(self.root).as_posix()
        if error:
            message += f" error={error}"
            extra["error"] = error
        self.logger.log(
            message,
            level=level,
            category="system",
            step="WorkspaceFileOperation",
            extra=extra,
        )
