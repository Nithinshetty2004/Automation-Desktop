"""Generate release/latest.json, SHA256SUMS.txt, and release/CHANGELOG.md from the built installer."""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.update_manifest import parse_manifest  # noqa: E402
from app.core.update_verifier import compute_sha256, is_valid_pe_executable  # noqa: E402
from app.core.version_service import parse_semver, read_app_version  # noqa: E402


def extract_release_notes(changelog_path: Path, version: str) -> str:
    if not changelog_path.is_file():
        return f"Release {version}"
    text = changelog_path.read_text(encoding="utf-8-sig")
    pattern = re.compile(rf"^##\s+\[?v?{re.escape(version)}\]?.*$", re.MULTILINE)
    match = pattern.search(text)
    if match:
        rest = text[match.end():]
        nxt = re.search(r"^##\s+", rest, re.MULTILINE)
        section = rest[: nxt.start()] if nxt else rest
        cleaned = section.strip()
        if cleaned:
            return cleaned
    # Fall back to first release section in CHANGELOG.md
    first = re.search(r"^##\s+.*$", text, re.MULTILINE)
    if first:
        rest = text[first.end():]
        nxt = re.search(r"^##\s+", rest, re.MULTILINE)
        cleaned = (rest[: nxt.start()] if nxt else rest).strip()
        if cleaned:
            return cleaned
    return f"Release {version}"


def generate_release_artifacts(
    version: str,
    installer_path: Path,
    repo: str = "",
    download_url: str = "",
    minimum_supported_version: str = "1.0.0",
    mandatory: bool = False,
    changelog_path: Path | None = None,
    output_dir: Path | None = None,
    verify_version_file: bool = True,
) -> tuple[Path, Path, Path]:
    ver_norm = str(parse_semver(version))
    min_norm = str(parse_semver(minimum_supported_version))

    if verify_version_file:
        disk_ver = str(parse_semver(read_app_version(ROOT)))
        if disk_ver != ver_norm:
            raise RuntimeError(
                f"Version mismatch: VERSION file is {disk_ver!r} but release version is {ver_norm!r}."
            )

    inst = Path(installer_path).resolve()
    if not inst.is_file():
        raise FileNotFoundError(f"Installer not found: {inst}")
    if not is_valid_pe_executable(inst):
        raise RuntimeError(f"Installer is not a valid Windows executable: {inst}")

    sha = compute_sha256(inst)
    out_dir = Path(output_dir or (ROOT / "release")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    resolved_url = (download_url or "").strip()
    if not resolved_url:
        clean_repo = (repo or "").strip().strip("/")
        if clean_repo and "/" in clean_repo:
            resolved_url = f"https://github.com/{clean_repo}/releases/download/v{ver_norm}/{inst.name}"
        else:
            raise ValueError(
                "Either --download-url or --repo (OWNER/REPOSITORY) is required to build latest.json."
            )

    notes_src = Path(changelog_path) if changelog_path else (ROOT / "CHANGELOG.md")
    notes = extract_release_notes(notes_src, ver_norm)
    release_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    payload = {
        "version": ver_norm,
        "minimum_supported_version": min_norm,
        "release_date": release_date,
        "download_url": resolved_url,
        "sha256": sha,
        "mandatory": bool(mandatory),
        "release_notes": notes,
    }
    # Validate generated manifest with the exact same runtime parser/validator
    parse_manifest(payload, allow_local_http=False)

    manifest_path = out_dir / "latest.json"
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(f"{sha}  {inst.name}\n", encoding="utf-8")

    rel_changelog = out_dir / "CHANGELOG.md"
    if notes_src.is_file() and notes_src.resolve() != rel_changelog.resolve():
        shutil.copy2(notes_src, rel_changelog)

    return manifest_path, sums_path, rel_changelog


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate Automation release manifest and checksums.")
    ap.add_argument("--version", default="", help="Release version or Git tag (default: VERSION file)")
    ap.add_argument("--installer", default=str(ROOT / "release" / "Automation-Setup.exe"))
    ap.add_argument("--repo", default=os.getenv("GITHUB_REPOSITORY", ""))
    ap.add_argument("--download-url", default="")
    ap.add_argument("--min-version", default="1.0.0")
    ap.add_argument("--mandatory", action="store_true")
    ap.add_argument("--output-dir", default=str(ROOT / "release"))
    ap.add_argument("--no-verify-version", action="store_true")
    args = ap.parse_args()

    ver = (args.version or read_app_version(ROOT)).strip()
    manifest_path, sums_path, _ = generate_release_artifacts(
        version=ver,
        installer_path=Path(args.installer),
        repo=args.repo,
        download_url=args.download_url,
        minimum_supported_version=args.min_version,
        mandatory=args.mandatory,
        output_dir=Path(args.output_dir),
        verify_version_file=not args.no_verify_version,
    )
    print(f"Generated {manifest_path}")
    print(f"Generated {sums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
