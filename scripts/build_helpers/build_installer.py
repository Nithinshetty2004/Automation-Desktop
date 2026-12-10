"""Build the Inno Setup installer and generate release/build-info.txt."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.version import read_app_version  # noqa: E402


def find_iscc() -> Path:
    candidates = [
        shutil.which("iscc"),
        shutil.which("ISCC.exe"),
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
        str(Path.home() / r"AppData\Local\Programs\Inno Setup 6\ISCC.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return Path(c)
    raise FileNotFoundError(
        "Inno Setup compiler (ISCC.exe) not found. Install Inno Setup 6 first."
    )


def _find_signtool() -> Path | None:
    found = shutil.which("signtool") or shutil.which("signtool.exe")
    if found:
        return Path(found)
    kits_root = Path(r"C:\Program Files (x86)\Windows Kits\10\bin")
    if kits_root.is_dir():
        candidates = sorted(kits_root.glob("*/x64/signtool.exe"), reverse=True)
        if candidates:
            return candidates[0]
    return None


def sign_binary_if_configured(binary_path: Path) -> bool:
    pfx_path = os.getenv("CODESIGN_PFX_PATH", "").strip()
    if not pfx_path:
        return False
    pfx = Path(pfx_path)
    if not pfx.is_file():
        raise FileNotFoundError(f"Configured code-signing certificate not found: {pfx}")
    signtool = _find_signtool()
    if signtool is None:
        raise FileNotFoundError("signtool.exe not found on build machine for Authenticode signing.")
    ts_url = os.getenv("CODESIGN_TIMESTAMP_URL", "http://timestamp.digicert.com").strip()
    pwd = os.getenv("CODESIGN_PFX_PASSWORD", "")
    cmd = [
        str(signtool),
        "sign",
        "/fd", "SHA256",
        "/tr", ts_url,
        "/td", "SHA256",
        "/f", str(pfx),
    ]
    if pwd:
        cmd.extend(["/p", pwd])
    cmd.append(str(binary_path))
    subprocess.run(cmd, check=True)
    print(f"Signed binary with Authenticode: {binary_path.name}")
    return True


def build_installer(build_number: str = "1") -> Path:
    dist_dir = ROOT / "dist" / "Automation"
    exe_path = dist_dir / "Automation.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(
            f"Missing Nuitka build at {dist_dir}. Run build_nuitka.py first."
        )
    sign_binary_if_configured(exe_path)

    iscc = find_iscc()
    version = read_app_version(ROOT)
    release_dir = ROOT / "release"
    release_dir.mkdir(parents=True, exist_ok=True)
    iss_path = ROOT / "installer" / "Automation.iss"

    cmd = [
        str(iscc),
        f"/DMyAppVersion={version}",
        f"/DMyBuildNumber={build_number}",
        str(iss_path),
    ]
    started_at = time.monotonic()
    print("Running Inno Setup:", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=ROOT, check=True)
    print(f"Inno Setup finished in {time.monotonic() - started_at:.1f}s", flush=True)

    setup_exe = release_dir / "Automation-Setup.exe"
    if not setup_exe.is_file():
        raise RuntimeError(f"Installer output missing: {setup_exe}")
    sign_binary_if_configured(setup_exe)

    digest = hashlib.sha256(setup_exe.read_bytes()).hexdigest()
    size_bytes = setup_exe.stat().st_size
    info_path = release_dir / "build-info.txt"
    info_path.write_text(
        "\n".join(
            [
                f"App Name       : Automation",
                f"Version        : {version}",
                f"Build Number   : {build_number}",
                f"Built At       : {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
                f"Installer File : {setup_exe.name}",
                f"Installer Size : {size_bytes:,} bytes",
                f"SHA-256        : {digest}",
                f"Nuitka Dist    : {dist_dir}",
                f"Install Target : %LocalAppData%\\Programs\\Automation",
                f"Data Storage   : <install folder>\\data (default) or %LocalAppData%\\Automation\\data",
                "",
            ]
        ),
        encoding="utf-8",
    )
    print(f"Installer built in {time.monotonic() - started_at:.1f}s total: {setup_exe} ({size_bytes / (1024 * 1024):.1f} MB)", flush=True)
    print(f"Build info written: {info_path}", flush=True)
    return setup_exe


def main() -> int:
    build_no = os.getenv("AUTOMATION_BUILD_NUMBER", "1")
    build_installer(build_number=build_no)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
