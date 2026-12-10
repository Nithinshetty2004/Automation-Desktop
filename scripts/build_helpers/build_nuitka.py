"""Build Automation as a self-contained Nuitka standalone distribution (dist/Automation)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.version_service import DATA_SCHEMA_VERSION, parse_semver, read_app_version  # noqa: E402


def _version_tuple(ver: str, build_no: str) -> str:
    parts = [p for p in ver.split(".") if p.isdigit()]
    while len(parts) < 3:
        parts.append("0")
    b = build_no if build_no.isdigit() else "1"
    return f"{parts[0]}.{parts[1]}.{parts[2]}.{b}"


def _verify_no_leaked_sources_or_secrets(dist_dir: Path) -> None:
    qss_path = dist_dir / "app" / "ui" / "theme" / "light.qss"
    if not qss_path.is_file() or qss_path.stat().st_size == 0:
        raise RuntimeError(f"Bundled Qt stylesheet is missing or empty: {qss_path}")

    forbidden_rel = [
        ".env",
        "keys_PLAINTEXT.txt",
        "worklist.xlsx",
        "THANA_NO.xlsx",
        "tools/keygen.py",
        "tests",
        "data",
    ]
    for rel in forbidden_rel:
        if (dist_dir / rel).exists():
            raise RuntimeError(f"Forbidden dev/secret artifact found in dist: {dist_dir / rel}")

    # Ensure zero loose application .py source files from app/ or automation_engine/ shipped uncompiled
    leaked_py = []
    for folder in ("app", "automation_engine"):
        sub = dist_dir / folder
        if sub.exists():
            leaked_py.extend(str(p.relative_to(dist_dir)) for p in sub.rglob("*.py"))
    if leaked_py:
        raise RuntimeError(f"Loose application .py files found in dist: {leaked_py[:10]}")


def default_jobs(explicit_jobs: int | str | None = None) -> int:
    """Resolve Nuitka parallel compiler worker count cleanly: 8 locally, 16 on GitHub Actions."""
    raw = str(explicit_jobs or os.getenv("AUTOMATION_BUILD_JOBS") or "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    if os.getenv("GITHUB_ACTIONS", "").strip().lower() == "true":
        return max(16, (os.cpu_count() or 4) * 4)
    return 8


def build(
    build_number: str = "1",
    clean: bool = True,
    expected_version: str = "",
    release_repo: str = "",
    manifest_url: str = "",
    expected_publisher: str = "",
    require_signature: bool = False,
    jobs: int | str | None = None,
    low_memory: bool = False,
) -> Path:
    version = str(parse_semver(read_app_version(ROOT)))
    if expected_version:
        exp_norm = str(parse_semver(expected_version))
        if exp_norm != version:
            raise RuntimeError(
                f"Version mismatch: VERSION is {version!r} but expected release tag/version is {exp_norm!r}."
            )
    file_ver = _version_tuple(version, build_number)

    build_dir = ROOT / "build" / "nuitka"
    dist_dir = ROOT / "dist" / "Automation"
    if clean:
        shutil.rmtree(build_dir, ignore_errors=True)
        shutil.rmtree(dist_dir, ignore_errors=True)
    build_dir.mkdir(parents=True, exist_ok=True)
    (ROOT / "dist").mkdir(parents=True, exist_ok=True)

    build_meta = build_dir / "build_meta.json"
    build_meta.write_text(
        json.dumps(
            {
                "app_name": "Automation",
                "version": version,
                "build_number": str(build_number),
                "data_schema_version": DATA_SCHEMA_VERSION,
                "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    update_cfg_src = ROOT / "config" / "update_config.json"
    base_cfg = json.loads(update_cfg_src.read_text(encoding="utf-8")) if update_cfg_src.is_file() else {}
    effective_repo = (release_repo or base_cfg.get("repository") or "").strip()
    effective_url = (manifest_url or base_cfg.get("manifest_url") or "").strip()
    if not effective_url and effective_repo and "/" in effective_repo:
        effective_url = f"https://github.com/{effective_repo.strip('/')}/releases/latest/download/latest.json"
    update_cfg_out = build_dir / "update_config.json"
    update_cfg_out.write_text(
        json.dumps(
            {
                "repository": effective_repo,
                "manifest_url": effective_url,
                "expected_publisher": (expected_publisher or base_cfg.get("expected_publisher") or "").strip(),
                "require_signature": bool(require_signature or base_cfg.get("require_signature", False)),
                "auto_check": bool(base_cfg.get("auto_check", True)),
                "check_interval_hours": float(base_cfg.get("check_interval_hours", 24)),
            },
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    icon_ico = ROOT / "resources" / "icons" / "icon.ico"
    env_example = ROOT / "config" / ".env.example"
    version_file = ROOT / "VERSION"
    resources_dir = ROOT / "resources"
    light_qss = ROOT / "app" / "ui" / "theme" / "light.qss"

    job_count = default_jobs(jobs)
    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        "--assume-yes-for-downloads",
        "--lto=no",
        f"--jobs={job_count}",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={icon_ico}",
        "--company-name=Automation",
        "--product-name=Automation",
        "--file-description=Automation Desktop Application",
        f"--file-version={file_ver}",
        f"--product-version={version}",
        "--output-filename=Automation.exe",
        f"--output-dir={build_dir}",
        "--enable-plugin=pyside6",
        "--include-package=app",
        "--include-package=automation_engine",
        "--include-package-data=ddddocr",
        "--include-package-data=playwright",
        "--include-package-data=onnxruntime",
        "--include-package-data=cv2",
        "--include-package-data=pymupdf",
        "--include-package-data=openpyxl",
        "--include-package-data=google.genai",
        "--include-distribution-metadata=google-genai",
        "--include-distribution-metadata=playwright",
        "--include-distribution-metadata=ddddocr",
        "--include-distribution-metadata=onnxruntime",
        "--include-distribution-metadata=openpyxl",
        "--include-distribution-metadata=pydantic",
        "--include-distribution-metadata=httpx",
        "--noinclude-custom-mode=google.genai.types:bytecode",
        "--noinclude-custom-mode=pymupdf.mupdf:bytecode",
        "--noinclude-custom-mode=sympy:bytecode",
        f"--include-data-dir={resources_dir}=resources",
        f"--include-data-file={light_qss}=app/ui/theme/light.qss",
        f"--include-data-file={env_example}=config/.env.example",
        f"--include-data-file={update_cfg_out}=config/update_config.json",
        f"--include-data-file={version_file}=VERSION",
        f"--include-data-file={build_meta}=build_meta.json",
        "--nofollow-import-to=tests",
        "--nofollow-import-to=tools",
        "--nofollow-import-to=scripts",
        "--nofollow-import-to=pytest",
        str(ROOT / "app_main.py"),
    ]
    if low_memory or os.getenv("AUTOMATION_LOW_MEMORY", "").strip().lower() in ("1", "true", "yes"):
        cmd.insert(cmd.index("--lto=no"), "--low-memory")

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.setdefault("NUITKA_CACHE_DIR", str(ROOT / "build" / "nuitka_cache"))
    print(f"Running Nuitka build (jobs={job_count}):")
    print(" ", " ".join(cmd))
    subprocess.run(cmd, cwd=ROOT, env=env, check=True)

    compiled_dist = build_dir / "app_main.dist"
    if not compiled_dist.is_dir():
        candidates = list(build_dir.glob("*.dist"))
        if not candidates:
            raise RuntimeError(f"Nuitka .dist folder not found in {build_dir}")
        compiled_dist = candidates[0]

    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    shutil.move(str(compiled_dist), str(dist_dir))

    exe_path = dist_dir / "Automation.exe"
    if not exe_path.is_file():
        raise RuntimeError(f"Expected executable not found: {exe_path}")

    # Ensure VC++ runtime DLLs are available locally for clean Windows hosts
    sys32 = Path(os.getenv("WINDIR", r"C:\Windows")) / "System32"
    pyside_dir = dist_dir / "PySide6"
    for dll in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        dest_dll = dist_dir / dll
        if not dest_dll.exists():
            for src_dir in (pyside_dir, sys32):
                cand = src_dir / dll
                if cand.is_file():
                    shutil.copy2(cand, dest_dll)
                    break

    _verify_no_leaked_sources_or_secrets(dist_dir)
    print(f"Nuitka standalone build ready: {dist_dir}")
    return dist_dir


def main() -> int:
    ap = argparse.ArgumentParser(description="Build Automation Nuitka standalone executable.")
    ap.add_argument("--no-clean", action="store_true", help="Reuse previous Nuitka build directory.")
    ap.add_argument("--build-number", default=os.getenv("AUTOMATION_BUILD_NUMBER", "1"))
    ap.add_argument("--verify-version", default=os.getenv("AUTOMATION_RELEASE_VERSION", ""))
    ap.add_argument("--repo", default=os.getenv("AUTOMATION_RELEASE_REPO", os.getenv("GITHUB_REPOSITORY", "")))
    ap.add_argument("--manifest-url", default=os.getenv("AUTOMATION_MANIFEST_URL", ""))
    ap.add_argument("--expected-publisher", default=os.getenv("AUTOMATION_PUBLISHER") or os.getenv("EXPECTED_PUBLISHER", ""))
    ap.add_argument("--require-signature", action="store_true")
    ap.add_argument("--jobs", type=int, default=0, help="Nuitka compiler jobs (default: 8 local, 16 on GitHub)")
    ap.add_argument("--low-memory", action="store_true", help="Pass --low-memory to Nuitka")
    args = ap.parse_args()

    build(
        build_number=args.build_number,
        clean=not args.no_clean,
        expected_version=args.verify_version,
        release_repo=args.repo,
        manifest_url=args.manifest_url,
        expected_publisher=args.expected_publisher,
        require_signature=args.require_signature or (
            os.getenv("AUTOMATION_REQUIRE_SIGNATURE", "").strip().lower() in ("1", "true", "yes")
        ),
        jobs=args.jobs or None,
        low_memory=args.low_memory,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
