import os
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .access import AccessSession, Level
from .applog import AppLogger


class DownloadsError(RuntimeError):
    """Base error for Downloads browsing/opening/deletion."""


class PathSecurityError(DownloadsError):
    """Raised on path traversal or symlink escape attempts."""


class DownloadsAuthError(DownloadsError):
    """Raised when System or Master Access Key authorization is missing or invalid."""


@dataclass
class DownloadEntry:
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
        n = self.size_bytes
        if n < 1024:
            return f"{n} B"
        if n < 1024 * 1024:
            return f"{n / 1024:.1f} KB"
        return f"{n / (1024 * 1024):.2f} MB"


@dataclass
class DownloadListResult:
    current_dir: Path
    rel_dir: str
    entries: list[DownloadEntry] = field(default_factory=list)
    error: str = ""


@dataclass
class DeleteSummary:
    item_count: int
    file_count: int
    folder_count: int
    total_bytes: int
    resolved_targets: list[Path] = field(default_factory=list)


@dataclass
class DeleteResult:
    deleted: list[Path] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)
    total_files: int = 0
    total_bytes: int = 0


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400):
            return True
    except OSError:
        return False
    return False


def _default_trash(path_str: str) -> None:
    from send2trash import send2trash

    send2trash(path_str)


def _default_open(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def _default_reveal(path: Path) -> None:
    if sys.platform == "win32":
        if path.is_file():
            subprocess.Popen(["explorer", f"/select,{path}"])
        else:
            subprocess.Popen(["explorer", str(path)])
    else:
        _default_open(path.parent if path.is_file() else path)


class DownloadsService:
    """Safe browser, opener, and Recycle Bin deleter for `data/downloads/`."""

    def __init__(
        self,
        downloads_dir: Path,
        logger: AppLogger | None = None,
        trash_fn=None,
        open_fn=None,
        reveal_fn=None,
    ):
        self.downloads_dir = Path(downloads_dir)
        self.logger = logger
        self._trash_fn = trash_fn or _default_trash
        self._open_fn = open_fn or _default_open
        self._reveal_fn = reveal_fn or _default_reveal

    def _root_resolved(self) -> Path:
        return self.downloads_dir.resolve()

    def resolve_safe_path(self, target: str | Path | None = None, allow_root: bool = False) -> Path:
        """Resolve `target` strictly inside `downloads_dir`, rejecting traversal and symlinks."""
        root = self._root_resolved()
        if target is None or str(target).strip() == "":
            if not allow_root:
                raise PathSecurityError("Cannot target the Downloads root directory for this operation.")
            return root

        raw = Path(target)
        if any(part == ".." for part in raw.parts):
            raise PathSecurityError(f"Path traversal ('..') is not allowed: {target}")

        candidate = raw if raw.is_absolute() else (root / raw)

        # Check every component from root down for symlinks / Windows junctions
        try:
            rel = candidate.absolute().relative_to(root)
        except ValueError as exc:
            # Also try resolved path check to provide consistent error
            try:
                resolved = candidate.resolve()
                rel = resolved.relative_to(root)
            except Exception:
                raise PathSecurityError(f"Access outside Downloads directory is blocked: {target}") from exc

        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.exists() and _is_reparse_or_symlink(cur):
                raise PathSecurityError(f"Symlink/junction paths are blocked inside Downloads: {cur.name}")

        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise PathSecurityError(f"Resolved path escapes Downloads directory: {target}")
        if resolved == root and not allow_root:
            raise PathSecurityError("Cannot delete or open the Downloads root folder directly.")
        return resolved

    def list_directory(self, rel_or_path: str | Path = "") -> DownloadListResult:
        try:
            current = self.resolve_safe_path(rel_or_path, allow_root=True)
        except PathSecurityError as exc:
            return DownloadListResult(current_dir=self._root_resolved(), rel_dir="", error=str(exc))

        root = self._root_resolved()
        if not current.exists():
            return DownloadListResult(
                current_dir=current,
                rel_dir="",
                error=f"Downloads directory does not exist yet: {current}",
            )
        if not current.is_dir():
            return DownloadListResult(
                current_dir=current,
                rel_dir="",
                error=f"Not a directory: {current}",
            )

        entries: list[DownloadEntry] = []
        errors: list[str] = []
        try:
            children = list(current.iterdir())
        except OSError as exc:
            return DownloadListResult(current_dir=current, rel_dir="", error=str(exc))

        for child in children:
            if _is_reparse_or_symlink(child):
                continue
            try:
                st = child.stat()
                is_dir = child.is_dir()
                rel = child.resolve().relative_to(root).as_posix()
                item_type = "Folder" if is_dir else (child.suffix.lstrip(".").upper() + " File" if child.suffix else "File")
                entries.append(DownloadEntry(
                    name=child.name,
                    rel_path=rel,
                    full_path=child.resolve(),
                    is_dir=is_dir,
                    item_type=item_type,
                    size_bytes=0 if is_dir else st.st_size,
                    modified_at=st.st_mtime,
                ))
            except OSError as exc:
                errors.append(f"{child.name}: {exc}")

        entries.sort(key=lambda e: (not e.is_dir, e.name.casefold()))
        rel_dir = "" if current == root else current.relative_to(root).as_posix()
        return DownloadListResult(
            current_dir=current,
            rel_dir=rel_dir,
            entries=entries,
            error="; ".join(errors),
        )

    def open_item(self, target: str | Path) -> Path:
        resolved = self.resolve_safe_path(target, allow_root=False)
        if not resolved.exists():
            raise FileNotFoundError(f"Item not found: {resolved}")
        self._open_fn(resolved)
        return resolved

    def reveal_in_explorer(self, target: str | Path | None = None) -> Path:
        resolved = self.resolve_safe_path(target, allow_root=True)
        if not resolved.exists():
            raise FileNotFoundError(f"Item not found: {resolved}")
        self._reveal_fn(resolved)
        return resolved

    def summarize_targets(self, targets: list[str | Path]) -> DeleteSummary:
        resolved_list: list[Path] = []
        seen: set[Path] = set()
        file_count = 0
        folder_count = 0
        total_bytes = 0

        for t in targets:
            res = self.resolve_safe_path(t, allow_root=False)
            if res in seen:
                continue
            if not res.exists():
                raise FileNotFoundError(f"Selected item no longer exists: {res}")
            seen.add(res)
            resolved_list.append(res)
            if res.is_file():
                file_count += 1
                total_bytes += res.stat().st_size
            elif res.is_dir():
                folder_count += 1
                for dirpath, _dirnames, filenames in os.walk(res, followlinks=False):
                    dp = Path(dirpath)
                    if _is_reparse_or_symlink(dp):
                        raise PathSecurityError(f"Symlink/junction found inside folder: {dp}")
                    for fn in filenames:
                        fp = dp / fn
                        if _is_reparse_or_symlink(fp):
                            raise PathSecurityError(f"Symlink found inside folder: {fp}")
                        file_count += 1
                        try:
                            total_bytes += fp.stat().st_size
                        except OSError:
                            pass

        return DeleteSummary(
            item_count=len(resolved_list),
            file_count=file_count,
            folder_count=folder_count,
            total_bytes=total_bytes,
            resolved_targets=resolved_list,
        )

    def _audit(
        self,
        system_id: str,
        deleted_path: str,
        file_count: int,
        total_size: int,
        outcome: str,
        level: str = "INFO",
        error: str = "",
        access_level: str = "SYSTEM",
    ) -> None:
        if not self.logger:
            return
        msg = (
            f"Downloads delete [{outcome}]: path={deleted_path} "
            f"files={file_count} size={total_size} access_level={access_level}"
        )
        if error:
            msg += f" error={error}"
        self.logger.log(
            msg,
            level=level,
            category="system",
            system_id=system_id,
            step="DownloadsDelete",
            extra={
                "access_level": access_level,
                "deleted_path": deleted_path,
                "file_count": file_count,
                "total_size_bytes": total_size,
                "outcome": outcome,
            },
        )

    def delete_items(
        self,
        targets: list[str | Path],
        access_session: AccessSession | None,
        system_id: str,
    ) -> DeleteResult:
        """Delete validated items inside `downloads_dir` using System or Master authorization."""
        sys_id = (system_id or "").strip()
        is_master = access_session is not None and access_session.has(Level.MASTER)
        if not sys_id and not is_master:
            self._audit("", str(targets), 0, 0, "denied_no_system_id", level="WARNING")
            raise DownloadsAuthError("SYSTEM_ID is not configured; cannot verify System Access Key.")

        if access_session is None or not access_session.has(Level.SYSTEM):
            self._audit(
                sys_id, str(targets), 0, 0, "denied_locked",
                level="WARNING", access_level="MASTER" if is_master else "SYSTEM",
            )
            raise DownloadsAuthError(
                f"Deletion requires the System Access Key for {sys_id} or the Master Access Key."
            )

        access_level = "MASTER" if is_master else "SYSTEM"
        summary = self.summarize_targets(targets)
        result = DeleteResult(total_files=summary.file_count, total_bytes=summary.total_bytes)

        for target in summary.resolved_targets:
            item_files, item_bytes = self._item_stats(target)
            try:
                self._trash_fn(str(target))
                result.deleted.append(target)
                self._audit(
                    sys_id, str(target), item_files, item_bytes, "success",
                    level="INFO", access_level=access_level,
                )
            except Exception as exc:
                err = str(exc)
                result.failed.append((target, err))
                self._audit(
                    sys_id, str(target), item_files, item_bytes, "failure",
                    level="ERROR", error=err, access_level=access_level,
                )

        access_session.touch()
        return result

    @staticmethod
    def _item_stats(target: Path) -> tuple[int, int]:
        if target.is_file():
            try:
                return 1, target.stat().st_size
            except OSError:
                return 1, 0
        count = 0
        total = 0
        for dirpath, _dn, fns in os.walk(target, followlinks=False):
            for fn in fns:
                count += 1
                try:
                    total += (Path(dirpath) / fn).stat().st_size
                except OSError:
                    pass
        return count, total
