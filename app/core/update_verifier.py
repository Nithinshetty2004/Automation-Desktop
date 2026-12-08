from __future__ import annotations

import hashlib
import json
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .update_manifest import UpdateManifest


@dataclass(frozen=True)
class VerificationResult:
    valid: bool
    sha256: str
    size_bytes: int
    pe_valid: bool
    signature_checked: bool
    signature_valid: bool
    publisher: str
    message: str


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def is_valid_pe_executable(path: Path) -> bool:
    """Verify minimum size, MZ header, and PE NT signature."""
    p = Path(path)
    try:
        if not p.is_file() or p.stat().st_size < 1024:
            return False
        with p.open("rb") as fh:
            dos = fh.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return False
            e_lfanew = struct.unpack_from("<I", dos, 0x3C)[0]
            if e_lfanew < 64 or e_lfanew > p.stat().st_size - 4:
                return False
            fh.seek(e_lfanew)
            return fh.read(4) == b"PE\x00\x00"
    except OSError:
        return False


def check_authenticode_signature(
    path: Path,
    expected_publisher: str = "",
) -> tuple[bool, str, str]:
    """Return (valid, publisher_subject, status_message) using Windows Authenticode."""
    p = str(Path(path).resolve()).replace("'", "''")
    ps_script = (
        f"$s = Get-AuthenticodeSignature -LiteralPath '{p}'; "
        "$subj = if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }; "
        "@{ Status = [string]$s.Status; StatusMessage = [string]$s.StatusMessage; Subject = $subj } "
        "| ConvertTo-Json -Compress"
    )
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return False, "", "Could not query Authenticode signature."
        data = json.loads(res.stdout.strip())
        status = str(data.get("Status") or "")
        subject = str(data.get("Subject") or "")
        msg = str(data.get("StatusMessage") or status)
        if status != "Valid":
            return False, subject, f"Signature status: {status} ({msg})".strip()
        if expected_publisher and expected_publisher.casefold() not in subject.casefold():
            return (
                False,
                subject,
                f"Publisher mismatch: expected {expected_publisher!r}, got {subject!r}",
            )
        return True, subject, f"Valid Authenticode signature ({subject or 'signed'})"
    except Exception as exc:
        return False, "", f"Signature check failed: {exc}"


def verify_installer(
    path: Path,
    manifest: UpdateManifest,
    expected_publisher: str = "",
    require_signature: bool = False,
    signature_checker: Callable[[Path, str], tuple[bool, str, str]] | None = None,
) -> VerificationResult:
    p = Path(path)
    if not p.is_file():
        return VerificationResult(
            valid=False, sha256="", size_bytes=0, pe_valid=False,
            signature_checked=False, signature_valid=False, publisher="",
            message=f"Installer file not found: {p}",
        )

    size_bytes = p.stat().st_size
    actual_sha = compute_sha256(p)
    if actual_sha != manifest.sha256.lower():
        return VerificationResult(
            valid=False, sha256=actual_sha, size_bytes=size_bytes, pe_valid=False,
            signature_checked=False, signature_valid=False, publisher="",
            message=f"SHA-256 mismatch (expected {manifest.sha256[:12]}..., got {actual_sha[:12]}...).",
        )

    pe_ok = is_valid_pe_executable(p)
    if not pe_ok:
        return VerificationResult(
            valid=False, sha256=actual_sha, size_bytes=size_bytes, pe_valid=False,
            signature_checked=False, signature_valid=False, publisher="",
            message="Downloaded file is not a valid Windows executable.",
        )

    if require_signature or expected_publisher.strip():
        checker = signature_checker or check_authenticode_signature
        sig_ok, publisher, sig_msg = checker(p, expected_publisher.strip())
        if not sig_ok:
            return VerificationResult(
                valid=False, sha256=actual_sha, size_bytes=size_bytes, pe_valid=True,
                signature_checked=True, signature_valid=False, publisher=publisher,
                message=f"SHA-256 valid, but digital signature verification failed: {sig_msg}",
            )
        return VerificationResult(
            valid=True, sha256=actual_sha, size_bytes=size_bytes, pe_valid=True,
            signature_checked=True, signature_valid=True, publisher=publisher,
            message=f"Verified (SHA-256 + Authenticode: {publisher or 'valid'}).",
        )

    return VerificationResult(
        valid=True, sha256=actual_sha, size_bytes=size_bytes, pe_valid=True,
        signature_checked=False, signature_valid=False, publisher="",
        message=f"Verified (SHA-256 {actual_sha[:12]}..., valid Windows PE).",
    )
