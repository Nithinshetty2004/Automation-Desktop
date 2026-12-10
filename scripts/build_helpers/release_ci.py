"""CI helper commands for validating release versions and verifying release artifacts."""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.update_manifest import parse_manifest  # noqa: E402
from app.core.version_service import parse_semver, read_app_version  # noqa: E402


def validate_version_cmd(
    *,
    release_version: str = "",
    min_version: str = "1.0.0",
    ref_type: str = "",
    ref_name: str = "",
    github_output: str = "",
) -> tuple[str, str]:
    disk_ver = str(parse_semver(read_app_version(ROOT)))
    min_norm = str(parse_semver((min_version or "1.0.0").strip()))

    if (ref_type or "").strip() == "tag":
        tag = (ref_name or "").strip()
        if not tag.startswith("v"):
            raise SystemExit(f"Invalid release tag {tag!r}: must start with v.")
        tag_ver = str(parse_semver(tag[1:]))
        if tag_ver != disk_ver:
            raise SystemExit(f"Tag version ({tag_ver}) does not match VERSION file ({disk_ver}).")
        rel_ver = tag_ver
    else:
        raw_inp = (release_version or "").strip()
        if raw_inp:
            cand = raw_inp[1:] if raw_inp.startswith("v") else raw_inp
            inp_ver = str(parse_semver(cand))
            if inp_ver != disk_ver:
                raise SystemExit(f"Input version ({inp_ver}) does not match VERSION file ({disk_ver}).")
            rel_ver = inp_ver
        else:
            rel_ver = disk_ver

    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(f"version={rel_ver}\n")
            fh.write(f"min_version={min_norm}\n")

    print(f"Release version validated: {rel_ver} (min_supported={min_norm})")
    return rel_ver, min_norm


def verify_release_cmd(*, expected_version: str, expected_repo: str) -> None:
    required_files = [
        ROOT / "dist" / "Automation" / "Automation.exe",
        ROOT / "release" / "Automation-Setup.exe",
        ROOT / "release" / "latest.json",
        ROOT / "release" / "SHA256SUMS.txt",
        ROOT / "release" / "CHANGELOG.md",
    ]
    for path in required_files:
        if not path.is_file():
            raise SystemExit(f"Missing build/release output: {path}")

    dist_root = ROOT / "dist" / "Automation"
    for src_name in ("app", "automation_engine"):
        src_dir = dist_root / src_name
        if src_dir.exists():
            leaked = list(src_dir.rglob("*.py"))
            if leaked:
                raise SystemExit(f"Found loose application .py files in {src_dir}: {leaked[:5]}")

    for forbidden in (
        ".env",
        "keys_PLAINTEXT.txt",
        "worklist.xlsx",
        "THANA_NO.xlsx",
        "data",
        "logs",
        "backups",
        "downloads",
        "returned_data",
        "chrome_profile",
    ):
        if (dist_root / forbidden).exists():
            raise SystemExit(f"Forbidden secret or runtime artifact bundled in {dist_root}: {forbidden}")

    setup = ROOT / "release" / "Automation-Setup.exe"
    size = setup.stat().st_size
    if size < 1024 * 1024:
        raise SystemExit(f"Installer unexpectedly small: {size} bytes")

    actual_sha = hashlib.sha256(setup.read_bytes()).hexdigest().lower()
    manifest = parse_manifest((ROOT / "release" / "latest.json").read_text(encoding="utf-8"), allow_local_http=False)
    exp_ver = str(parse_semver(expected_version))
    exp_url = f"https://github.com/{expected_repo}/releases/download/v{exp_ver}/Automation-Setup.exe"
    if manifest.version != exp_ver:
        raise SystemExit(f"Manifest version mismatch: {manifest.version} != {exp_ver}")
    if manifest.sha256 != actual_sha:
        raise SystemExit(f"Manifest SHA-256 mismatch: {manifest.sha256} != {actual_sha}")
    if manifest.download_url != exp_url:
        raise SystemExit(f"Manifest download_url mismatch: {manifest.download_url} != {exp_url}")

    print(f"Verified installer ({size:,} bytes), SHA-256 ({actual_sha}), and latest.json cleanly.")


def main() -> int:
    ap = argparse.ArgumentParser(description="CI helper for version validation and release verification.")
    sub = ap.add_subparsers(dest="command", required=True)

    v_cmd = sub.add_parser("validate-version")
    v_cmd.add_argument("--release-version", default=os.getenv("INPUT_REL_VER", ""))
    v_cmd.add_argument("--min-version", default=os.getenv("INPUT_MIN_VER", "1.0.0"))
    v_cmd.add_argument("--ref-type", default=os.getenv("GITHUB_REF_TYPE", ""))
    v_cmd.add_argument("--ref-name", default=os.getenv("GITHUB_REF_NAME", ""))
    v_cmd.add_argument("--github-output", default=os.getenv("GITHUB_OUTPUT", ""))

    r_cmd = sub.add_parser("verify-release")
    r_cmd.add_argument("--expected-version", required=True)
    r_cmd.add_argument("--expected-repo", required=True)

    args = ap.parse_args()
    if args.command == "validate-version":
        validate_version_cmd(
            release_version=args.release_version,
            min_version=args.min_version,
            ref_type=args.ref_type,
            ref_name=args.ref_name,
            github_output=args.github_output,
        )
    elif args.command == "verify-release":
        verify_release_cmd(
            expected_version=args.expected_version,
            expected_repo=args.expected_repo,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
