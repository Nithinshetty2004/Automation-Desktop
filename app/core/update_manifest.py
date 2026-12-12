from __future__ import annotations

import inspect
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .version_service import parse_semver

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PLACEHOLDER_HASHES = frozenset({"0" * 64, "f" * 64})


def build_ssl_context() -> ssl.SSLContext:
    """Build an SSLContext combining OS trust store and certifi's CA bundle."""
    ctx = ssl.create_default_context()
    try:
        import certifi

        cafile = certifi.where()
        if cafile and os.path.isfile(cafile):
            ctx.load_verify_locations(cafile=cafile)
    except Exception:
        pass
    return ctx


def open_url(req: urllib.request.Request, timeout_s: float):
    """Open `req` with `build_ssl_context()` for HTTPS while staying compatible with test stubs."""
    url = str(getattr(req, "full_url", "") or "")
    if url.lower().startswith("https://"):
        ctx = build_ssl_context()
        try:
            sig = inspect.signature(urllib.request.urlopen)
            if "context" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return urllib.request.urlopen(req, timeout=timeout_s, context=ctx)
        except (TypeError, ValueError):
            pass
    return urllib.request.urlopen(req, timeout=timeout_s)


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
    with open_url(req, timeout_s=timeout_s) as resp:
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise urllib.error.HTTPError(validated_url, status, "HTTP error", resp.headers, None)
        body = resp.read()
    return parse_manifest(body, allow_local_http=allow_local_http)


def _fetch_json_or_text(url: str, headers: dict[str, str] | None = None, timeout_s: float = 15.0, allow_local_http: bool = True) -> bytes:
    validated_url = validate_download_url(url, allow_local_http=allow_local_http)
    req_headers = {"Accept": "application/json, text/plain;q=0.8", "User-Agent": "Automation-Updater/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(validated_url, headers=req_headers, method="GET")
    with open_url(req, timeout_s=timeout_s) as resp:
        status = getattr(resp, "status", 200)
        if status >= 400:
            raise urllib.error.HTTPError(validated_url, status, "HTTP error", resp.headers, None)
        return resp.read()


def _sha256_from_sums_text(sums_text: str, filename: str) -> str:
    for line in sums_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _SHA256_RE.match(parts[0]):
            target = parts[-1].lstrip("*").strip()
            if target == filename or target.endswith(f"/{filename}"):
                return parts[0].lower()
    return ""


def _fetch_github_releases_atom(
    repo: str,
    timeout_s: float = 15.0,
    headers: dict[str, str] | None = None,
    allow_local_http: bool = True,
    limit: int = 20,
) -> list[UpdateManifest]:
    """Fallback release discovery via public GitHub releases.atom feed (not rate-limited like api.github.com)."""
    atom_url = f"https://github.com/{repo}/releases.atom"
    atom_headers = {"Accept": "application/atom+xml, application/xml;q=0.9, text/xml;q=0.8"}
    if headers:
        atom_headers.update(headers)
    body = _fetch_json_or_text(
        atom_url,
        headers=atom_headers,
        timeout_s=timeout_s,
        allow_local_http=allow_local_http,
    )
    try:
        root = ET.fromstring(body.decode("utf-8", errors="replace"))
    except ET.ParseError as exc:
        raise ManifestValidationError(f"Invalid releases.atom XML: {exc}") from exc

    ns_prefix = ""
    if root.tag.startswith("{") and "}" in root.tag:
        ns_prefix = root.tag[: root.tag.index("}") + 1]

    tag_entries: list[tuple[str, str, str]] = []
    seen_vers: set[str] = set()
    for entry in root.findall(f"{ns_prefix}entry"):
        raw_tag = ""
        for link in entry.findall(f"{ns_prefix}link"):
            href = str(link.attrib.get("href") or "").strip()
            if "/releases/tag/" in href:
                raw_tag = urllib.parse.unquote(href.rsplit("/releases/tag/", 1)[-1].split("?", 1)[0].strip("/"))
                break
        if not raw_tag:
            id_el = entry.find(f"{ns_prefix}id")
            if id_el is not None and id_el.text:
                raw_tag = id_el.text.strip().rsplit("/", 1)[-1]
        if not raw_tag:
            title_el = entry.find(f"{ns_prefix}title")
            if title_el is not None and title_el.text:
                raw_tag = title_el.text.strip().split()[0]
        if not raw_tag:
            continue
        try:
            rel_ver = str(parse_semver(raw_tag))
        except ValueError:
            continue
        if rel_ver in seen_vers:
            continue
        seen_vers.add(rel_ver)
        upd_el = entry.find(f"{ns_prefix}updated")
        rel_date = (upd_el.text.strip() if upd_el is not None and upd_el.text else "") or "unknown"
        tag_entries.append((raw_tag, rel_ver, rel_date))
        if len(tag_entries) >= max(1, int(limit)):
            break

    by_ver: dict[str, UpdateManifest] = {}
    for raw_tag, rel_ver, rel_date in tag_entries:
        base_dl = f"https://github.com/{repo}/releases/download/{urllib.parse.quote(raw_tag, safe='')}"
        manifest: UpdateManifest | None = None
        try:
            manifest = fetch_manifest(
                f"{base_dl}/latest.json",
                timeout_s=timeout_s,
                headers=headers,
                allow_local_http=allow_local_http,
            )
        except Exception:
            manifest = None

        if manifest is None:
            try:
                sums_raw = _fetch_json_or_text(
                    f"{base_dl}/SHA256SUMS.txt",
                    headers=headers,
                    timeout_s=timeout_s,
                    allow_local_http=allow_local_http,
                ).decode("utf-8", errors="replace")
                exe_name = "Automation-Setup.exe"
                sha = _sha256_from_sums_text(sums_raw, exe_name)
                if not sha:
                    alt_name = f"Automation-Setup-{rel_ver}.exe"
                    sha = _sha256_from_sums_text(sums_raw, alt_name)
                    if sha:
                        exe_name = alt_name
                if sha:
                    manifest = parse_manifest(
                        {
                            "version": rel_ver,
                            "minimum_supported_version": "1.0.0",
                            "release_date": rel_date,
                            "download_url": f"{base_dl}/{exe_name}",
                            "sha256": sha,
                            "mandatory": False,
                            "release_notes": f"Release {rel_ver}",
                        },
                        allow_local_http=allow_local_http,
                    )
            except Exception:
                manifest = None

        if manifest is not None and manifest.version not in by_ver:
            by_ver[manifest.version] = manifest

    return sorted(by_ver.values(), key=lambda m: parse_semver(m.version), reverse=True)


def fetch_github_releases(
    repository: str,
    timeout_s: float = 15.0,
    headers: dict[str, str] | None = None,
    allow_local_http: bool = True,
    limit: int = 20,
    api_url: str = "",
) -> list[UpdateManifest]:
    """Fetch available non-draft GitHub Releases for `repository` as UpdateManifest objects (newest first)."""
    repo = (repository or "").strip().strip("/")
    url = (api_url or "").strip()
    if not url:
        if not repo or "/" not in repo:
            return []
        url = f"https://api.github.com/repos/{repo}/releases?per_page={max(1, min(100, int(limit)))}"

    by_ver: dict[str, UpdateManifest] = {}
    primary_exc: Exception | None = None
    try:
        body = _fetch_json_or_text(url, headers=headers, timeout_s=timeout_s, allow_local_http=allow_local_http)
        try:
            items = json.loads(body.decode("utf-8", errors="strict"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ManifestValidationError(f"Invalid releases JSON: {exc}") from exc
        if not isinstance(items, list):
            raise ManifestValidationError("GitHub releases response must be a JSON array.")

        for rel in items:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            raw_tag = str(rel.get("tag_name") or "").strip()
            try:
                rel_ver = str(parse_semver(raw_tag))
            except ValueError:
                continue
            assets = rel.get("assets") or []
            if not isinstance(assets, list):
                assets = []

            manifest_asset = None
            exe_asset = None
            sums_asset = None
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                name = str(asset.get("name") or "").strip()
                low = name.lower()
                if low == "latest.json":
                    manifest_asset = asset
                elif low == "automation-setup.exe" or (exe_asset is None and low.endswith(".exe")):
                    exe_asset = asset
                elif low == "sha256sums.txt":
                    sums_asset = asset

            manifest: UpdateManifest | None = None
            if manifest_asset and manifest_asset.get("browser_download_url"):
                try:
                    manifest = fetch_manifest(
                        str(manifest_asset["browser_download_url"]),
                        timeout_s=timeout_s,
                        headers=headers,
                        allow_local_http=allow_local_http,
                    )
                except Exception:
                    manifest = None

            if manifest is None and exe_asset and exe_asset.get("browser_download_url"):
                exe_url = str(exe_asset["browser_download_url"])
                exe_name = str(exe_asset.get("name") or "Automation-Setup.exe")
                sha = ""
                raw_digest = str(exe_asset.get("digest") or "").strip().lower()
                if raw_digest.startswith("sha256:"):
                    cand = raw_digest.split(":", 1)[1].strip()
                    if _SHA256_RE.match(cand):
                        sha = cand
                if not sha and sums_asset and sums_asset.get("browser_download_url"):
                    try:
                        sums_raw = _fetch_json_or_text(
                            str(sums_asset["browser_download_url"]),
                            headers=headers,
                            timeout_s=timeout_s,
                            allow_local_http=allow_local_http,
                        ).decode("utf-8", errors="replace")
                        sha = _sha256_from_sums_text(sums_raw, exe_name)
                    except Exception:
                        sha = ""
                if sha:
                    rel_date = str(rel.get("published_at") or rel.get("created_at") or "").strip() or "unknown"
                    notes = str(rel.get("body") or "").strip() or f"Release {rel_ver}"
                    try:
                        manifest = parse_manifest(
                            {
                                "version": rel_ver,
                                "minimum_supported_version": "1.0.0",
                                "release_date": rel_date,
                                "download_url": exe_url,
                                "sha256": sha,
                                "mandatory": False,
                                "release_notes": notes,
                            },
                            allow_local_http=allow_local_http,
                        )
                    except ManifestValidationError:
                        manifest = None

            if manifest is not None and manifest.version not in by_ver:
                by_ver[manifest.version] = manifest
    except Exception as exc:
        primary_exc = exc

    if not by_ver and not (api_url or "").strip() and repo and "/" in repo:
        try:
            atom_releases = _fetch_github_releases_atom(
                repo,
                timeout_s=timeout_s,
                headers=headers,
                allow_local_http=allow_local_http,
                limit=limit,
            )
            if atom_releases:
                return atom_releases
        except Exception:
            if primary_exc is not None:
                raise primary_exc
            return []

    if primary_exc is not None and not by_ver:
        raise primary_exc

    return sorted(by_ver.values(), key=lambda m: parse_semver(m.version), reverse=True)

