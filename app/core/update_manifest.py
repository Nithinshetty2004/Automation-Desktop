from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .version_service import parse_semver

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PLACEHOLDER_HASHES = frozenset({"0" * 64, "f" * 64})


class ManifestValidationError(ValueError):
    """Raised when a release manifest is missing required fields or fails validation."""


@dataclass(frozen=True)
class UpdateManifest:
    version: str
    minimum_supported_version: str
    release_date: str
    download_url: str
    sha256: str
    mandatory: bool = False
    release_notes: str = ""


def sanitize_url_for_log(url: str) -> str:
    """Strip query parameters and credentials from URLs before logging."""
    try:
        parsed = urllib.parse.urlsplit(str(url or ""))
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    except Exception:
        return "<invalid-url>"


def validate_download_url(url: str, allow_local_http: bool = True) -> str:
    text = str(url or "").strip()
    if not text:
        raise ManifestValidationError("Manifest download_url is missing.")
    parsed = urllib.parse.urlsplit(text)
    if parsed.username or parsed.password:
        raise ManifestValidationError("Manifest download_url must not contain embedded credentials.")
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return text
    if allow_local_http and scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return text
    raise ManifestValidationError(f"Unsupported or insecure download_url scheme: {scheme!r}")


def parse_manifest(raw: str | bytes | dict, allow_local_http: bool = True) -> UpdateManifest:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="strict")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ManifestValidationError(f"Invalid manifest JSON: {exc}") from exc
    else:
        data = raw

    if not isinstance(data, dict):
        raise ManifestValidationError("Manifest JSON must be an object.")

    raw_ver = str(data.get("version") or "").strip()
    if not raw_ver:
        raise ManifestValidationError("Manifest 'version' is required.")
    try:
        parsed_ver = str(parse_semver(raw_ver))
    except ValueError as exc:
        raise ManifestValidationError(str(exc)) from exc

    raw_min = str(data.get("minimum_supported_version") or "").strip()
    if raw_min:
        try:
            parsed_min = str(parse_semver(raw_min))
        except ValueError as exc:
            raise ManifestValidationError(f"Invalid minimum_supported_version: {exc}") from exc
    else:
        parsed_min = "0.0.0"

    release_date = str(data.get("release_date") or "").strip()
    if not release_date:
        raise ManifestValidationError("Manifest 'release_date' is required.")

    download_url = validate_download_url(
        str(data.get("download_url") or ""),
        allow_local_http=allow_local_http,
    )

    sha256 = str(data.get("sha256") or "").strip().lower()
    if not _SHA256_RE.match(sha256) or sha256 in _PLACEHOLDER_HASHES:
        raise ManifestValidationError("Manifest 'sha256' must be a valid 64-character hex digest.")

    mandatory_raw = data.get("mandatory", False)
    if isinstance(mandatory_raw, bool):
        mandatory = mandatory_raw
    elif isinstance(mandatory_raw, str):
        mandatory = mandatory_raw.strip().lower() in ("1", "true", "yes")
    else:
        raise ManifestValidationError("Manifest 'mandatory' must be a boolean.")

    release_notes = str(data.get("release_notes") or "").strip()

    return UpdateManifest(
        version=parsed_ver,
        minimum_supported_version=parsed_min,
        release_date=release_date,
        download_url=download_url,
        sha256=sha256,
        mandatory=mandatory,
        release_notes=release_notes,
    )


def fetch_manifest(
    manifest_url: str,
    timeout_s: float = 15.0,
    headers: dict[str, str] | None = None,
    allow_local_http: bool = True,
) -> UpdateManifest:
    validated_url = validate_download_url(manifest_url, allow_local_http=allow_local_http)
    req_headers = {"Accept": "application/json", "User-Agent": "Automation-Updater/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(validated_url, headers=req_headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise urllib.error.HTTPError(validated_url, status, "HTTP error", resp.headers, None)
        body = resp.read()
    return parse_manifest(body, allow_local_http=allow_local_http)
