import json
import os
import re
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .access import AccessSession, Level
from .applog import AppLogger
from .deed_lookup import same_deed_no
from .filesystem import is_reparse_or_symlink as _is_reparse_or_symlink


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


_DEED_FOLDER_RE = re.compile(r"^deed_([^_]+)(?:_|$)", re.IGNORECASE)


@dataclass(frozen=True)
class DeedFolderInfo:
    name: str
    deed_no: str
    full_path: Path
    modified_at: float
    already_exported: bool = False


@dataclass
class ZipExportResult:
    zip_path: Path
    mode: str
    exported_folders: list[str] = field(default_factory=list)
    exported_deeds: list[str] = field(default_factory=list)
    skipped_exported: list[str] = field(default_factory=list)
    missing_deeds: list[str] = field(default_factory=list)
    file_count: int = 0
    total_bytes: int = 0


def _extract_deed_no_from_folder(folder: Path) -> str:
    match = _DEED_FOLDER_RE.match(folder.name)
    if match:
        return match.group(1).strip()
    meta_file = folder / "meta.json"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(meta, dict):
                return str(meta.get("doct_no") or "").strip()
        except (OSError, ValueError):
            pass
    return ""


def _parse_deed_numbers_input(raw: list[str] | str | None) -> list[str]:
    if raw is None:
        return []
    parts = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in parts:
        token = str(part or "").strip()
        if not token:
            continue
        key = str(int(token)) if token.isdigit() else token.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(token)
    return cleaned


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
        export_history_path: Path | None = None,
    ):
        self.downloads_dir = Path(downloads_dir)
        self.logger = logger
        self._trash_fn = trash_fn or _default_trash
        self._open_fn = open_fn or _default_open
        self._reveal_fn = reveal_fn or _default_reveal
        self.export_history_path = (
            Path(export_history_path)
            if export_history_path is not None
            else (self.downloads_dir.parent / ".downloads_zip_history.json")
        )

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

    def load_zip_history(self) -> set[str]:
        path = Path(self.export_history_path)
        if not path.is_file():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        items = data.get("exported_folders") if isinstance(data, dict) else []
        return {str(name).strip() for name in items if str(name).strip()} if isinstance(items, list) else set()

    def _save_zip_history(self, exported: set[str]) -> None:
        path = Path(self.export_history_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        payload = {"exported_folders": sorted(exported)}
        try:
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise

    def clear_zip_history(self) -> int:
        existing = self.load_zip_history()
        count = len(existing)
        path = Path(self.export_history_path)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        if self.logger and count:
            self.logger.info(
                f"Cleared ZIP download history ({count} deed folder(s)).",
                category="system",
                step="DownloadsZipHistoryClear",
            )
        return count

    def list_deed_folders(self) -> list[DeedFolderInfo]:
        root = self._root_resolved()
        if not root.is_dir():
            return []
        history = self.load_zip_history()
        folders: list[DeedFolderInfo] = []
        for child in root.iterdir():
            if _is_reparse_or_symlink(child) or not child.is_dir():
                continue
            if not child.name.lower().startswith("deed_"):
                continue
            resolved = self.resolve_safe_path(child.name, allow_root=False)
            try:
                mtime = resolved.stat().st_mtime
            except OSError:
                mtime = 0.0
            folders.append(
                DeedFolderInfo(
                    name=resolved.name,
                    deed_no=_extract_deed_no_from_folder(resolved),
                    full_path=resolved,
                    modified_at=mtime,
                    already_exported=resolved.name in history,
                )
            )
        folders.sort(key=lambda f: (f.modified_at, f.name.casefold()))
        return folders

    def select_deed_folders(
        self,
        mode: str = "all",
        count: int | None = None,
        deed_numbers: list[str] | str | None = None,
    ) -> tuple[list[DeedFolderInfo], list[str], list[str]]:
        """Select deed folders to zip cleanly according to mode (`all`, `count`, or `deed_numbers`).

        In `count` mode, folders present in ZIP download history are excluded so previously
        downloaded deeds are never returned again. `all` and `deed_numbers` include matching
        folders even if they were downloaded before.
        """
        folders = self.list_deed_folders()
        if not folders:
            raise DownloadsError("No deed folders found in Downloads.")

        norm_mode = (mode or "all").strip().lower()
        if norm_mode == "all":
            return folders, [], []

        if norm_mode == "count":
            if count is None or int(count) < 1:
                raise DownloadsError("Enter a number of deeds greater than or equal to 1.")
            limit = int(count)
            skipped = [f.name for f in folders if f.already_exported]
            remaining = [f for f in folders if not f.already_exported]
            if not remaining:
                raise DownloadsError(
                    "All deed folders have already been downloaded in ZIP exports. "
                    "Use 'All Deeds' or 'Specific Deed Numbers' to re-download, or reset export history."
                )
            return remaining[:limit], skipped, []

        if norm_mode == "deed_numbers":
            requested = _parse_deed_numbers_input(deed_numbers)
            if not requested:
                raise DownloadsError("Enter one or more comma-separated deed numbers.")
            selected: list[DeedFolderInfo] = []
            seen_names: set[str] = set()
            missing: list[str] = []
            for token in requested:
                matched = [
                    f for f in folders
                    if (f.deed_no and same_deed_no(f.deed_no, token)) or f.name.casefold() == token.casefold()
                ]
                if not matched:
                    missing.append(token)
                    continue
                for folder in matched:
                    if folder.name not in seen_names:
                        seen_names.add(folder.name)
                        selected.append(folder)
            if not selected:
                raise DownloadsError(f"No matching deed folder(s) found for: {', '.join(missing)}")
            return selected, [], missing

        raise DownloadsError(f"Unsupported ZIP export mode: {mode!r}")

    def export_deeds_zip(
        self,
        dest_zip: str | Path,
        mode: str = "all",
        count: int | None = None,
        deed_numbers: list[str] | str | None = None,
        system_id: str = "",
    ) -> ZipExportResult:
        """Package selected deed folders into an atomic .zip file and update ZIP download history."""
        out = Path(dest_zip)
        if out.suffix.lower() != ".zip":
            out = out.with_suffix(".zip")
        out = out.resolve()
        if out.exists() and out.is_dir():
            raise DownloadsError(f"Destination cannot be a directory: {out}")

        selected, skipped, missing = self.select_deed_folders(
            mode=mode,
            count=count,
            deed_numbers=deed_numbers,
        )

        # Validate every target path & file before creating archive (block symlinks/junctions)
        entries_to_zip: list[tuple[Path, str]] = []
        total_bytes = 0
        for folder in selected:
            resolved_dir = self.resolve_safe_path(folder.name, allow_root=False)
            has_files = False
            for dirpath, _dirnames, filenames in os.walk(resolved_dir, followlinks=False):
                dp = Path(dirpath)
                if _is_reparse_or_symlink(dp):
                    raise PathSecurityError(f"Symlink/junction blocked inside deed folder: {dp.name}")
                for fn in sorted(filenames):
                    fp = dp / fn
                    if _is_reparse_or_symlink(fp):
                        raise PathSecurityError(f"Symlink blocked inside deed folder: {fp.name}")
                    has_files = True
                    arcname = fp.relative_to(resolved_dir.parent).as_posix()
                    entries_to_zip.append((fp, arcname))
                    try:
                        total_bytes += fp.stat().st_size
                    except OSError:
                        pass
            if not has_files:
                entries_to_zip.append((resolved_dir, resolved_dir.name + "/"))

        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
        try:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for src, arcname in entries_to_zip:
                    if src.is_dir():
                        zf.writestr(arcname, b"")
                    else:
                        zf.write(src, arcname=arcname)
            os.replace(tmp, out)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

        history = self.load_zip_history()
        history.update(f.name for f in selected)
        self._save_zip_history(history)

        file_count = sum(1 for src, _ in entries_to_zip if not src.is_dir())
        result = ZipExportResult(
            zip_path=out,
            mode=(mode or "all").strip().lower(),
            exported_folders=[f.name for f in selected],
            exported_deeds=[f.deed_no or f.name for f in selected],
            skipped_exported=skipped,
            missing_deeds=missing,
            file_count=file_count,
            total_bytes=total_bytes,
        )
        if self.logger:
            self.logger.info(
                f"Exported {len(selected)} deed folder(s) to {out.name} "
                f"(mode={result.mode}, files={file_count}, bytes={total_bytes})",
                category="system",
                system_id=(system_id or "").strip() or None,
                step="DownloadsZipExport",
                extra={
                    "mode": result.mode,
                    "zip_path": str(out),
                    "exported_folders": result.exported_folders,
                    "skipped_previously_exported": len(skipped),
                    "missing_deeds": missing,
                },
            )
        return result
