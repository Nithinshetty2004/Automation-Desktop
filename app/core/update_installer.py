from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .controller import RunState
from .update_verifier import check_authenticode_signature, is_valid_pe_executable
from .version_service import compare_versions, parse_semver


_INSTALLER_VER_RE = re.compile(r"^Automation-Setup-(.+)\.exe(?:\.part)?$", re.IGNORECASE)


@dataclass(frozen=True)
class WorkerWaitResult:
    stopped: bool
    waiting_manual: bool = False
    reason: str = ""


@dataclass(frozen=True)
class InstallLaunchResult:
    launched: bool
    waiting_manual: bool = False
    postponed: bool = False
    script_path: Path | None = None
    backup_installer_path: Path | None = None
    reason: str = ""


@dataclass(frozen=True)
class PostUpdateOutcome:
    had_pending: bool
    succeeded: bool = False
    from_version: str = ""
    target_version: str = ""
    current_version: str = ""
    message: str = ""


def wait_for_worker_graceful_stop(
    controller,
    timeout_s: float = 60.0,
    poll_s: float = 0.25,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> WorkerWaitResult:
    """Request graceful stop if worker is running and wait without force-killing Chrome or worker."""
    snap = controller.snapshot()
    if snap.state == RunState.STOPPED:
        return WorkerWaitResult(stopped=True)
    if snap.state == RunState.WAITING_MANUAL:
        return WorkerWaitResult(
            stopped=False,
            waiting_manual=True,
            reason=(
                "Worker is waiting for manual deed submission. "
                "Finish/continue the manual submission first; update postponed safely."
            ),
        )

    controller.request_stop()
    deadline = clock() + max(0.5, float(timeout_s))
    while clock() < deadline:
        snap = controller.snapshot()
        if snap.state == RunState.STOPPED:
            return WorkerWaitResult(stopped=True)
        if snap.state == RunState.WAITING_MANUAL:
            return WorkerWaitResult(
                stopped=False,
                waiting_manual=True,
                reason=(
                    "Worker reached a manual deed submission prompt. "
                    "Continue or resolve manual submission before updating."
                ),
            )
        sleeper(poll_s)

    return WorkerWaitResult(
        stopped=False,
        waiting_manual=False,
        reason=(
            f"Worker is still finishing the current deed after {int(timeout_s)}s; "
            "update postponed safely without force-killing Chrome or the worker."
        ),
    )


def preserve_previous_installer(updates_dir: Path, installer_path: Path) -> Path | None:
    """Keep a rollback copy of the last installed setup package cleanly outside data/."""
    prev_dir = Path(updates_dir) / "previous"
    last_marker = Path(updates_dir) / "current_installer.txt"
    backup_path: Path | None = None
    if last_marker.is_file():
        try:
            old_installer = Path(last_marker.read_text(encoding="utf-8").strip())
            if old_installer.is_file() and old_installer.resolve() != Path(installer_path).resolve():
                prev_dir.mkdir(parents=True, exist_ok=True)
                backup_path = prev_dir / old_installer.name
                shutil.copy2(old_installer, backup_path)
        except OSError:
            pass
    try:
        Path(updates_dir).mkdir(parents=True, exist_ok=True)
        last_marker.write_text(str(Path(installer_path).resolve()), encoding="utf-8")
    except OSError:
        pass
    return backup_path


def _version_from_ms_ls(ms: int, ls: int) -> str | None:
    major = (ms >> 16) & 0xFFFF
    minor = ms & 0xFFFF
    patch = (ls >> 16) & 0xFFFF
    if (major, minor, patch) == (0, 0, 0):
        return None
    if major > 999 or minor > 999 or patch > 9999:
        return None
    return f"{major}.{minor}.{patch}"


def extract_installer_version(path: Path) -> str | None:
    """Detect SemVer X.Y.Z from PE VS_FIXEDFILEINFO metadata or filename fallback."""
    p = Path(path)
    if not p.is_file():
        return None

    # 1. Native Windows Version API
    if os.name == "nt":
        try:
            ver_dll = ctypes.windll.version
            handle = ctypes.c_uint32(0)
            size = ver_dll.GetFileVersionInfoSizeW(str(p), ctypes.byref(handle))
            if size:
                buf = ctypes.create_string_buffer(size)
                if ver_dll.GetFileVersionInfoW(str(p), 0, size, buf):
                    ptr = ctypes.c_void_p()
                    length = ctypes.c_uint32(0)
                    if ver_dll.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)) and length.value >= 52:
                        raw = ctypes.string_at(ptr.value, 52)
                        sig, _struc, file_ms, file_ls, prod_ms, prod_ls = struct.unpack_from("<6I", raw, 0)
                        if sig == 0xFEEF04BD:
                            ver = _version_from_ms_ls(prod_ms, prod_ls) or _version_from_ms_ls(file_ms, file_ls)
                            if ver:
                                return str(parse_semver(ver))
        except Exception:
            pass

    # 2. Pure-Python VS_FIXEDFILEINFO scan fallback (useful across environments / synthetic PE files)
    try:
        marker = b"\xbd\x04\xef\xfe\x00\x00\x01\x00"
        overlap = b""
        chunk_size = 4 * 1024 * 1024
        with p.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                buf = overlap + chunk
                start = 0
                while True:
                    idx = buf.find(marker, start)
                    if idx < 0:
                        break
                    if idx + 24 <= len(buf):
                        file_ms, file_ls, prod_ms, prod_ls = struct.unpack_from("<4I", buf, idx + 8)
                        ver = _version_from_ms_ls(prod_ms, prod_ls) or _version_from_ms_ls(file_ms, file_ls)
                        if ver:
                            try:
                                return str(parse_semver(ver))
                            except ValueError:
                                pass
                    start = idx + 4
                overlap = buf[-32:] if len(buf) > 32 else buf
    except OSError:
        pass

    # 3. Versioned filename fallback (e.g. Automation-Setup-1.0.2.exe)
    m = _INSTALLER_VER_RE.match(p.name)
    if m:
        try:
            return str(parse_semver(m.group(1)))
        except ValueError:
            pass
    return None


def import_rollback_installer(
    source_path: Path,
    updates_dir: Path,
    installed_version: str,
    version_override: str = "",
    data_dir: Path | None = None,
    expected_publisher: str = "",
    require_signature: bool = False,
    signature_checker: Callable[[Path, str], tuple[bool, str, str]] | None = None,
) -> tuple[str, Path]:
    """Validate and cache a user-supplied older installer (.exe) into updates_dir/previous/."""
    src = Path(source_path)
    if not src.is_file():
        raise FileNotFoundError(f"Installer file not found: {src}")
    if src.suffix.lower() != ".exe":
        raise ValueError("Please select a Windows .exe installer file.")
    if not is_valid_pe_executable(src):
        raise ValueError("Selected file is not a valid Windows executable (.exe).")

    if require_signature or expected_publisher.strip():
        checker = signature_checker or check_authenticode_signature
        sig_ok, _pub, sig_msg = checker(src, expected_publisher.strip())
        if not sig_ok:
            raise ValueError(f"Installer digital signature check failed: {sig_msg}")

    override = (version_override or "").strip()
    if override:
        ver = str(parse_semver(override))
    else:
        detected = extract_installer_version(src)
        if not detected:
            raise ValueError(
                "Could not detect installer version automatically from file properties or filename."
            )
        ver = detected

    if compare_versions(ver, installed_version) >= 0:
        raise ValueError(
            f"Imported installer version v{ver} must be older than installed v{installed_version}."
        )

    dest_root = (Path(updates_dir) / "previous").resolve()
    if data_dir is not None:
        resolved_data = Path(data_dir).resolve()
        allowed_updates_root = (resolved_data / "updates").resolve()
        in_data = dest_root == resolved_data or dest_root.is_relative_to(resolved_data)
        in_allowed_updates = dest_root == allowed_updates_root or dest_root.is_relative_to(allowed_updates_root)
        if in_data and not in_allowed_updates:
            raise ValueError("Rollback staging directory must not point into user data files.")

    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / f"Automation-Setup-{ver}.exe"
    if src.resolve() == dest.resolve():
        return ver, dest

    part = dest_root / f"Automation-Setup-{ver}.exe.part"
    try:
        shutil.copy2(src, part)
        os.replace(part, dest)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return ver, dest


def list_local_rollback_installers(updates_dir: Path, installed_version: str) -> list[tuple[str, Path]]:
    """Return locally cached older installers (< installed_version), newest older version first."""
    root = Path(updates_dir)
    by_ver: dict[str, Path] = {}
    for directory in (root, root / "previous"):
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not entry.is_file() or entry.name.lower().endswith(".part"):
                continue
            m = _INSTALLER_VER_RE.match(entry.name)
            if not m:
                continue
            try:
                ver = str(parse_semver(m.group(1)))
                if compare_versions(ver, installed_version) >= 0:
                    continue
            except ValueError:
                continue
            if not is_valid_pe_executable(entry):
                continue
            by_ver.setdefault(ver, entry)
    return sorted(by_ver.items(), key=lambda item: parse_semver(item[0]), reverse=True)


def list_newer_cached_installers(updates_dir: Path, keep_version: str) -> list[Path]:
    """List downloaded installers or partial downloads strictly newer than `keep_version` inside updates_dir."""
    root = Path(updates_dir).resolve()
    newer: list[Path] = []
    for directory in (root, root / "previous"):
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not entry.is_file():
                continue
            try:
                resolved = entry.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            m = _INSTALLER_VER_RE.match(entry.name)
            if not m:
                continue
            try:
                ver = str(parse_semver(m.group(1)))
                if compare_versions(ver, keep_version) > 0:
                    newer.append(entry)
            except ValueError:
                continue
    return newer


def delete_newer_installers(updates_dir: Path, keep_version: str) -> list[Path]:
    """Delete downloaded installers strictly newer than `keep_version` (never touching user data/)."""
    deleted: list[Path] = []
    for target in list_newer_cached_installers(updates_dir, keep_version):
        try:
            target.unlink(missing_ok=True)
            deleted.append(target)
        except OSError:
            pass
    marker = Path(updates_dir) / "current_installer.txt"
    if marker.is_file():
        try:
            cur_text = marker.read_text(encoding="utf-8").strip()
            if cur_text and not Path(cur_text).exists():
                marker.unlink(missing_ok=True)
        except OSError:
            pass
    return deleted


def record_pending_update(
    updates_dir: Path,
    from_version: str,
    target_version: str,
    installer_path: Path,
    system_id: str = "",
    action: str = "update",
) -> Path:
    root = Path(updates_dir)
    root.mkdir(parents=True, exist_ok=True)
    pending = root / "pending_update.json"
    payload = {
        "action": (action or "update").strip().lower(),
        "from_version": from_version,
        "target_version": target_version,
        "installer_path": str(Path(installer_path).resolve()),
        "system_id": system_id,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = pending.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, pending)
    return pending


def _cleanup_applied_installer(
    updates_dir: Path,
    installer_str: str,
    logger=None,
    system_id: str = "",
) -> bool:
    """Delete the downloaded update installer `.exe` after verifying the update succeeded."""
    raw = (installer_str or "").strip()
    if not raw:
        return False
    root = Path(updates_dir).resolve()
    prev_dir = (root / "previous").resolve()
    try:
        inst = Path(raw).resolve()
        inst.relative_to(root)
    except (OSError, ValueError):
        return False
    if inst.parent == prev_dir:
        return False

    deleted = False
    if inst.is_file():
        try:
            inst.unlink(missing_ok=True)
            deleted = not inst.exists()
        except OSError:
            deleted = False

    marker = root / "current_installer.txt"
    if marker.is_file():
        try:
            cur_raw = marker.read_text(encoding="utf-8").strip()
            if cur_raw and Path(cur_raw).resolve() == inst:
                marker.unlink(missing_ok=True)
        except OSError:
            pass

    if deleted and logger:
        logger.info(
            f"Deleted installed update package: {inst.name}",
            category="system",
            system_id=system_id or None,
            step="UpdateCleanup",
            extra={"deleted_installer": str(inst)},
        )
    return deleted


def evaluate_post_update_startup(
    current_version: str,
    updates_dir: Path,
    logger=None,
    system_id: str = "",
) -> PostUpdateOutcome:
    """Check pending_update.json on startup to verify whether an update succeeded or failed."""
    root = Path(updates_dir)
    pending = root / "pending_update.json"
    if not pending.is_file():
        return PostUpdateOutcome(had_pending=False, current_version=current_version)

    try:
        data = json.loads(pending.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pending.unlink(missing_ok=True)
        return PostUpdateOutcome(had_pending=False, current_version=current_version)

    action = str(data.get("action") or "update").strip().lower()
    from_ver = str(data.get("from_version") or "")
    target_ver = str(data.get("target_version") or "")
    exit_file = root / "last_install_exit_code.txt"
    exit_code = None
    if exit_file.is_file():
        try:
            exit_code = int(exit_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            exit_code = None

    pending.unlink(missing_ok=True)
    exit_file.unlink(missing_ok=True)

    if action == "rollback":
        succeeded = bool(target_ver) and compare_versions(current_version, target_ver) == 0 and (
            exit_code in (None, 0)
        )
        verdict = "rolled back"
    else:
        succeeded = bool(target_ver) and compare_versions(current_version, target_ver) >= 0 and (
            exit_code in (None, 0)
        )
        verdict = "updated"

    if succeeded:
        if action == "update":
            _cleanup_applied_installer(
                root,
                str(data.get("installer_path") or ""),
                logger=logger,
                system_id=system_id,
            )
        msg = f"Application {verdict} successfully from {from_ver} to {current_version}."
        if logger:
            logger.info(
                msg,
                category="system",
                system_id=system_id or None,
                step="UpdateVerify",
                extra={
                    "action": action,
                    "from_version": from_ver,
                    "target_version": target_ver,
                    "current_version": current_version,
                },
            )
    else:
        detail = f"installer exit code {exit_code}" if exit_code not in (None, 0) else f"still running {current_version}"
        noun = "Rollback" if action == "rollback" else "Update"
        msg = (
            f"{noun} to {target_ver} did not complete ({detail}). "
            "Previous application and user data remain preserved."
        )
        if logger:
            logger.error(
                msg,
                category="system",
                system_id=system_id or None,
                step="UpdateVerify",
                extra={"from_version": from_ver, "target_version": target_ver, "current_version": current_version, "exit_code": exit_code},
            )

    return PostUpdateOutcome(
        had_pending=True,
        succeeded=succeeded,
        from_version=from_ver,
        target_version=target_ver,
        current_version=current_version,
        message=msg,
    )


def write_updater_script(
    updates_dir: Path,
    installer_path: Path,
    target_exe: Path,
    pid: int,
    install_dir: Path | None = None,
) -> Path:
    """Create a standalone Windows batch helper to wait for app exit, run Inno Setup, and relaunch."""
    root = Path(updates_dir)
    root.mkdir(parents=True, exist_ok=True)
    script = root / "apply_update.cmd"
    exit_marker = root / "last_install_exit_code.txt"
    update_log = root / "apply_update.log"
    setup_log = root / "inno_setup.log"

    dir_arg = f' /DIR="{Path(install_dir).resolve()}"' if install_dir else ""
    lines = [
        "@echo off",
        "setlocal enabledelayedexpansion",
        f"set APP_PID={int(pid)}",
        f'set INSTALLER="{Path(installer_path).resolve()}"',
        f'set RELAUNCH_EXE="{Path(target_exe).resolve()}"',
        f'set EXIT_FILE="{exit_marker.resolve()}"',
        f'set UPDATE_LOG="{update_log.resolve()}"',
        f'set SETUP_LOG="{setup_log.resolve()}"',
        "",
        "echo [%DATE% %TIME%] Waiting for APP_PID=%APP_PID% to exit... > %UPDATE_LOG%",
        "for /L %%i in (1,1,60) do (",
        '    tasklist /FI "PID eq %APP_PID%" /NH 2>nul | find "%APP_PID%" >nul',
        "    if errorlevel 1 goto settle_before_setup",
        "    ping -n 2 127.0.0.1 >nul",
        ")",
        "echo [%DATE% %TIME%] APP_PID=%APP_PID% still running after 60s; forcing UI exit... >> %UPDATE_LOG%",
        "taskkill /F /PID %APP_PID% >> %UPDATE_LOG% 2>&1",
        "",
        ":settle_before_setup",
        "ping -n 3 127.0.0.1 >nul",
        "echo [%DATE% %TIME%] Running installer %INSTALLER% >> %UPDATE_LOG%",
        f'start /wait "" %INSTALLER% /SILENT /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS /NORESTART /SUPPRESSMSGBOXES /LOG=%SETUP_LOG%{dir_arg}',
        "set INST_RC=%ERRORLEVEL%",
        "echo [%DATE% %TIME%] Installer exited with code %INST_RC% >> %UPDATE_LOG%",
        "> %EXIT_FILE% echo %INST_RC%",
        "",
        "if exist %RELAUNCH_EXE% (",
        "    echo [%DATE% %TIME%] Relaunching %RELAUNCH_EXE% >> %UPDATE_LOG%",
        '    start "" %RELAUNCH_EXE%',
        ")",
        "endlocal",
        "",
    ]
    script.write_text("\r\n".join(lines), encoding="utf-8")
    return script


def default_script_launcher(script_path: Path) -> None:
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        ["cmd.exe", "/c", str(script_path)],
        cwd=str(Path(script_path).parent),
        creationflags=creation,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def prepare_and_launch_update(
    installer_path: Path,
    controller,
    current_version: str,
    target_version: str,
    updates_dir: Path,
    target_exe: Path,
    install_dir: Path | None = None,
    system_id: str = "",
    wait_timeout_s: float = 60.0,
    launcher: Callable[[Path], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    action: str = "update",
) -> InstallLaunchResult:
    wait_res = wait_for_worker_graceful_stop(
        controller,
        timeout_s=wait_timeout_s,
        clock=clock,
        sleeper=sleeper,
    )
    if not wait_res.stopped:
        return InstallLaunchResult(
            launched=False,
            waiting_manual=wait_res.waiting_manual,
            postponed=True,
            reason=wait_res.reason,
        )

    backup_installer = None if action == "rollback" else preserve_previous_installer(updates_dir, installer_path)
    record_pending_update(
        updates_dir=updates_dir,
        from_version=current_version,
        target_version=target_version,
        installer_path=installer_path,
        system_id=system_id,
        action=action,
    )
    script = write_updater_script(
        updates_dir=updates_dir,
        installer_path=installer_path,
        target_exe=target_exe,
        pid=os.getpid(),
        install_dir=install_dir,
    )
    (launcher or default_script_launcher)(script)
    return InstallLaunchResult(
        launched=True,
        script_path=script,
        backup_installer_path=backup_installer,
        reason="Updater helper launched; closing application cleanly to install update.",
    )
