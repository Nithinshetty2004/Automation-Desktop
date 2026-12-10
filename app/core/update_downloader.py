from __future__ import annotations

import os
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .update_manifest import sanitize_url_for_log, validate_download_url


class DownloadError(RuntimeError):
    """Raised when downloading an update package fails."""


class DownloadCancelledError(DownloadError):
    """Raised when a download is cancelled by the user or shutdown."""


@dataclass(frozen=True)
class DownloadProgress:
    bytes_downloaded: int
    total_bytes: int
    percent: int


def download_installer(
    url: str,
    dest_dir: Path,
    filename: str = "Automation-Setup.exe",
    progress_cb: Callable[[DownloadProgress], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    max_retries: int = 3,
    retry_delay_s: float = 1.0,
    timeout_s: float = 30.0,
    headers: dict[str, str] | None = None,
    min_free_margin_bytes: int = 50 * 1024 * 1024,
    allow_local_http: bool = True,
    data_dir: Path | None = None,
    disk_usage_fn=shutil.disk_usage,
    sleeper=time.sleep,
) -> Path:
    """Download installer to `dest_dir` with resume-on-retry and atomic final placement."""
    validated_url = validate_download_url(url, allow_local_http=allow_local_http)
    dest_root = Path(dest_dir).resolve()

    if data_dir is not None:
        resolved_data = Path(data_dir).resolve()
        allowed_updates_root = (resolved_data / "updates").resolve()
        in_data = dest_root == resolved_data or dest_root.is_relative_to(resolved_data)
        in_allowed_updates = dest_root == allowed_updates_root or dest_root.is_relative_to(allowed_updates_root)
        if in_data and not in_allowed_updates:
            raise DownloadError("Update staging directory must not overwrite user data files.")

    dest_root.mkdir(parents=True, exist_ok=True)
    target = dest_root / filename
    part = dest_root / f"{filename}.part"

    attempt = 0
    last_error: Exception | None = None
    attempts_limit = max(1, int(max_retries))

    while attempt < attempts_limit:
        attempt += 1
        if cancel_check and cancel_check():
            raise DownloadCancelledError("Download cancelled.")

        existing_bytes = part.stat().st_size if part.is_file() else 0
        req_headers = {"User-Agent": "Automation-Updater/1.0"}
        if headers:
            req_headers.update(headers)
        if existing_bytes > 0:
            req_headers["Range"] = f"bytes={existing_bytes}-"

        req = urllib.request.Request(validated_url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                status = getattr(resp, "status", 200)
                if status == 200 and existing_bytes > 0:
                    # Server ignored Range; restart clean from offset 0
                    existing_bytes = 0
                elif status == 416 and existing_bytes > 0:
                    # Requested range unsatisfied (file already complete or changed)
                    part.unlink(missing_ok=True)
                    existing_bytes = 0
                    raise DownloadError("Partial download range mismatch; retrying fresh download.")

                content_len_raw = resp.headers.get("Content-Length")
                remaining_len = int(content_len_raw) if content_len_raw and content_len_raw.isdigit() else 0
                total_bytes = (existing_bytes + remaining_len) if remaining_len > 0 else 0

                if remaining_len > 0:
                    free_bytes = disk_usage_fn(dest_root).free
                    required = remaining_len + max(0, int(min_free_margin_bytes))
                    if free_bytes < required:
                        raise DownloadError(
                            f"Insufficient disk space in {dest_root}: need {required:,} bytes, "
                            f"only {free_bytes:,} bytes free."
                        )

                mode = "ab" if existing_bytes > 0 and status == 206 else "wb"
                written = existing_bytes if mode == "ab" else 0

                with part.open(mode) as out_fh:
                    while True:
                        if cancel_check and cancel_check():
                            raise DownloadCancelledError("Download cancelled.")
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out_fh.write(chunk)
                        written += len(chunk)
                        if progress_cb:
                            pct = int(min(100, (written * 100) // total_bytes)) if total_bytes > 0 else 0
                            progress_cb(DownloadProgress(written, total_bytes, pct))

                if total_bytes > 0 and written < total_bytes:
                    raise DownloadError(
                        f"Incomplete download ({written}/{total_bytes} bytes from {sanitize_url_for_log(validated_url)})."
                    )

            os.replace(part, target)
            if progress_cb:
                final_size = target.stat().st_size
                progress_cb(DownloadProgress(final_size, final_size, 100))
            return target

        except DownloadCancelledError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and part.is_file():
                part.unlink(missing_ok=True)
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError, DownloadError) as exc:
            last_error = exc
            if isinstance(exc, DownloadError) and "Insufficient disk space" in str(exc):
                raise

        if attempt < attempts_limit and retry_delay_s > 0:
            sleeper(retry_delay_s * attempt)

    raise DownloadError(
        f"Download failed after {attempts_limit} attempt(s) from "
        f"{sanitize_url_for_log(validated_url)}: {last_error}"
    )
