import base64
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout

from .config import OUT_DIR
from .session import SessionLost, session_lost
from .state import volume_signature
from .util import log


def _extract_pdf(resp):
    body = resp.body()
    if body[:4] == b"%PDF":
        return body, body
    try:
        data = resp.json()
    except Exception:
        return None, body
    stack = [data]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, str) and len(v) > 100:
            try:
                raw = base64.b64decode(v.split(",")[-1])
                if raw[:4] == b"%PDF":
                    return raw, body
            except Exception:
                pass
    return None, body


def _recover_mojibake_pdf(pdf_bytes: bytes) -> bytes:
    """Reverse a UTF-8 encoding of Windows-1252-decoded PDF bytes."""
    text = pdf_bytes.decode("utf-8", errors="strict")
    undefined_cp1252 = {"\u0081": 0x81, "\u008d": 0x8D, "\u008f": 0x8F, "\u0090": 0x90, "\u009d": 0x9D}
    recovered = bytearray()
    for position, char in enumerate(text):
        if char in undefined_cp1252:
            recovered.append(undefined_cp1252[char])
            continue
        try:
            recovered.extend(char.encode("cp1252"))
        except UnicodeEncodeError as exc:
            raise ValueError(
                f"Cannot recover PDF character U+{ord(char):04X} at text position {position}"
            ) from exc
    result = bytes(recovered)
    if not result.startswith(b"%PDF-"):
        raise ValueError("Recovered data does not have a PDF header")
    if b"%%EOF" not in result[-2048:]:
        raise ValueError("Recovered data has no PDF EOF marker near the end")
    return result


def _repair_pdf_if_needed(pdf_bytes: bytes) -> bytes:
    corrupted_header_marker = b"\xc3\xa2\xc3\xa3\xc3\x8f\xc3\x93"
    if corrupted_header_marker not in pdf_bytes[:96]:
        return pdf_bytes
    repaired = _recover_mojibake_pdf(pdf_bytes)
    log(f"Recovered PDF byte encoding: {len(pdf_bytes):,} -> {len(repaired):,} bytes")
    return repaired


FETCH_ATTEMPTS = 3
FETCH_TIMEOUT_MS = 45_000
LIST_TIMEOUT_MS = 20_000
PROCESS_TIMEOUT_MS = 20_000
ITEM_TIMEOUT_MS = 10_000
YEAR_TIMEOUT_MS = 10_000
SELECT_ATTEMPTS = 2

# "/deed/list/" does not match "/deed-completed/list/", "/deed-progress/list/" or "/pres-year/list/deed".
LIST_URL_PART = {"P": "/deed/list/", "I": "/deed-progress/list/"}
OTHER_STATUS = {"P": "I", "I": "P"}
STATUS_NAME = {"P": "Pending", "I": "In-Progress"}


@dataclass
class ListResult:
    ok: bool
    deeds: list = field(default_factory=list)
    reason: str = ""

    @property
    def empty(self):
        """True only when the list loaded successfully and holds no deeds."""
        return self.ok and not self.deeds


@dataclass
class Outcome:
    kind: str  # ready | deed | empty | all_tried | failed
    deed: str = None
    folder: Path = None
    reason: str = ""
    labels: list = field(default_factory=list)
    reused_pdf: bool = False


def _fetch_with_retry(page):
    """Click Fetch Details and wait for both responses, retrying on timeouts."""
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        started = time.time()
        try:
            with page.expect_response(
                lambda r: r.url.endswith("/metadata/details"), timeout=FETCH_TIMEOUT_MS
            ) as details, page.expect_response(
                lambda r: "/file/v1/read/stream/" in r.url, timeout=FETCH_TIMEOUT_MS
            ) as stream:
                page.get_by_text("Fetch Details").first.click()
            log(f"Fetch Details: both responses received on attempt {attempt} in {time.time() - started:.1f}s")
            return details.value, stream.value
        except PWTimeout:
            if session_lost(page):
                raise SessionLost() from None
            log(
                f"Fetch Details attempt {attempt}/{FETCH_ATTEMPTS} timed out "
                f"(details received: {details.is_done()}, PDF stream received: {stream.is_done()})"
            )
            if attempt == FETCH_ATTEMPTS:
                raise
            page.wait_for_timeout(2000)


def _select_deed(page, item, label):
    """Click the deed in the dropdown and return the pres-year response. Fetch Details needs it."""
    for attempt in range(1, SELECT_ATTEMPTS + 1):
        started = time.time()
        try:
            if attempt > 1:
                page.locator("#deed_no").click(timeout=ITEM_TIMEOUT_MS)
                item.wait_for(state="visible", timeout=ITEM_TIMEOUT_MS)
            with page.expect_response(lambda r: "/pres-year/list/deed" in r.url, timeout=YEAR_TIMEOUT_MS) as info:
                item.click()
            log(f"Deed selection: pres-year response on attempt {attempt} in {time.time() - started:.1f}s")
            return info.value
        except PWTimeout:
            if session_lost(page):
                raise SessionLost() from None
            shown = page.locator("#deed_no").input_value().strip()
            log(
                f"Deed selection attempt {attempt}/{SELECT_ATTEMPTS}: no pres-year response in "
                f"{YEAR_TIMEOUT_MS // 1000}s (#deed_no shows {shown!r}, wanted {label!r})"
            )
    raise RuntimeError(f"Deed {label}: the portal never returned the presentation year")


def _download_selected(page, item, row_cells, list_status):
    started = time.time()
    label = item.inner_text().strip()
    year_resp = _select_deed(page, item, label)
    year_req = year_resp.request.post_data_json
    log(f"Deed selected: {year_req}")
    try:
        log(f"Presentation years offered: {year_resp.json().get('data')}")
    except Exception:
        log("pres-year response was not readable JSON")

    details_resp, stream_resp = _fetch_with_retry(page)

    details_req = details_resp.request.post_data_json
    stream_req = stream_resp.request.post_data_json
    volume_id = year_req["volume_id"]
    deed_no = details_req["doct_no"]
    year = details_req["presentation_year"]
    if not str(year or "").strip():
        raise RuntimeError(f"Fetch Details was sent without a presentation year: {details_req}")

    folder = OUT_DIR / f"deed_{deed_no}_{year}_vol{volume_id}"
    folder.mkdir(parents=True, exist_ok=True)

    pdf, raw = _extract_pdf(stream_resp)
    if pdf:
        pdf_path = folder / f"{volume_id}_{deed_no}_{year}.pdf"
        try:
            pdf = _repair_pdf_if_needed(pdf)
        except (UnicodeDecodeError, ValueError) as exc:
            original_path = folder / f"{volume_id}_{deed_no}_{year}_unrepaired.pdf"
            original_path.write_bytes(pdf)
            log(f"WARNING: PDF encoding recovery failed: {exc}. Original bytes saved to {original_path}")
            raise
        pdf_path.write_bytes(pdf)
        log(f"PDF saved: {pdf_path} ({len(pdf)} bytes)")
    else:
        (folder / "stream_raw.bin").write_bytes(raw)
        log("WARNING: stream response was not a PDF or base64 PDF. Raw body saved as stream_raw.bin")

    try:
        (folder / "details.json").write_text(
            json.dumps(details_resp.json(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        log("details response was not JSON, skipped details.json")

    meta = {
        **details_req,
        "volume_id": volume_id,
        "file_path": stream_req.get("file_path"),
        "module_id": stream_req.get("module_id"),
        "list_row": row_cells,
        "list_status": list_status,
        "pdf_saved": bool(pdf),
        "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    log(f"Download complete: {folder} (select + fetch + save took {time.time() - started:.1f}s)")
    return folder


def _list_matcher(status):
    part = LIST_URL_PART[status]
    return lambda r: r.request.method == "POST" and part in r.url


def _change_status(page, status):
    """Select a Deed Status and return the matching list response (raises PWTimeout)."""
    with page.expect_response(_list_matcher(status), timeout=LIST_TIMEOUT_MS) as info:
        page.locator("#deed_status").select_option(value=status)
    return info.value


def _parse_list(resp):
    if not resp.ok:
        return ListResult(False, reason=f"list request returned HTTP {resp.status}")
    try:
        body = resp.json()
    except Exception:
        return ListResult(False, reason="list response was not JSON")
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(body, dict) or body.get("status") is not True or not isinstance(data, list):
        return ListResult(False, reason=f"unexpected list response: {str(body)[:200]}")
    deeds = []
    for entry in data:
        if not isinstance(entry, dict) or entry.get("doct_no") is None:
            return ListResult(False, reason=f"list entry without doct_no: {str(entry)[:200]}")
        label = str(entry["doct_no"]).strip()
        if label in deeds:
            log(f"WARNING: deed number {label} appears more than once in the list")
            continue
        deeds.append(label)
    if not deeds and body.get("count") not in (0, "0"):
        return ListResult(False, reason=f"empty data but count={body.get('count')!r}")
    deeds.sort(key=lambda d: (0, int(d), "") if d.isdigit() else (1, 0, d))
    return ListResult(True, deeds)


def _wait_visible_fast(page, locator, timeout_ms: int) -> None:
    """Wait for `locator` in 0.5s slices, raising SessionLost immediately on portal logout."""
    if session_lost(page):
        raise SessionLost()
    deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
    while True:
        if session_lost(page):
            raise SessionLost()
        try:
            if locator.is_visible():
                return
        except Exception:
            pass
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise PWTimeout(f"Timed out after {timeout_ms}ms waiting for element")
        try:
            locator.wait_for(state="visible", timeout=min(500, remaining_ms))
            return
        except PWTimeout:
            if session_lost(page):
                raise SessionLost() from None
            if time.monotonic() >= deadline:
                raise


def reload_list(page, status, attempts=2):
    """Force-load the Pending ('P') or In-Progress ('I') list and report what the portal returned.

    A timeout or bad response is a failure, never an empty list.
    """
    started = time.time()
    select = page.locator("#deed_status")
    reason = f"{STATUS_NAME[status]} list did not load (timeout)"
    resp = None

    for attempt in range(1, attempts + 1):
        try:
            _wait_visible_fast(page, select, PROCESS_TIMEOUT_MS)
            try:
                page.wait_for_load_state("networkidle", timeout=2_500)
            except PWTimeout:
                if session_lost(page):
                    raise SessionLost() from None
            if select.input_value() == status:
                # onchange only fires on a change, so move away first
                try:
                    _change_status(page, OTHER_STATUS[status])
                except PWTimeout:
                    if session_lost(page):
                        raise SessionLost() from None
                    log(f"{STATUS_NAME[status]} list: the switch to {STATUS_NAME[OTHER_STATUS[status]]} gave no response")
            resp = _change_status(page, status)
            break
        except PWTimeout:
            if session_lost(page):
                raise SessionLost() from None
            try:
                shown = select.input_value()
            except Exception:
                shown = "unknown"
            log(f"{STATUS_NAME[status]} list: no response on attempt {attempt}/{attempts} (#deed_status shows {shown!r})")

    if resp is None:
        log(f"{STATUS_NAME[status]} list FAILED: {reason}")
        return ListResult(False, reason=reason)
    if getattr(resp, "status", 200) == 401:
        raise SessionLost()

    result = _parse_list(resp)
    if result.ok:
        log(f"{STATUS_NAME[status]} list loaded: {len(result.deeds)} deed(s) in {time.time() - started:.1f}s; "
            f"ascending: {result.deeds[:30]}")
    else:
        log(f"{STATUS_NAME[status]} list FAILED: {result.reason}")
    return result


def process_volume(page, row):
    """Click Process on the matched row and wait for the Search Index page."""
    started = time.time()
    row.get_by_text("Process", exact=True).first.click()
    try:
        _wait_visible_fast(page, page.locator("#deed_status"), PROCESS_TIMEOUT_MS)
    except PWTimeout:
        if session_lost(page):
            raise SessionLost() from None
        log("Process: Search Index page did not open")
        return Outcome("failed", reason="Search Index page did not open after Process")
    log(f"Process: Search Index page opened in {time.time() - started:.1f}s")
    return Outcome("ready")


def _same_deed_no(a, b) -> bool:
    sa = str(a or "").strip()
    sb = str(b or "").strip()
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    if sa.isdigit() and sb.isdigit():
        return int(sa) == int(sb)
    return False


def _is_valid_pdf(pdf_path: Path) -> bool:
    try:
        if not pdf_path.is_file() or pdf_path.stat().st_size <= 0:
            return False
        with pdf_path.open("rb") as fh:
            return fh.read(4) == b"%PDF"
    except OSError:
        return False


def _folder_pdf_path(folder: Path, meta: dict | None = None) -> Path | None:
    folder = Path(folder)
    if isinstance(meta, dict):
        vol_id = str(meta.get("volume_id") or "").strip()
        doct_no = str(meta.get("doct_no") or "").strip()
        year = str(meta.get("presentation_year") or "").strip()
        if vol_id and doct_no and year:
            expected = folder / f"{vol_id}_{doct_no}_{year}.pdf"
            if _is_valid_pdf(expected):
                return expected
    for candidate in sorted(folder.glob("*.pdf")):
        if "_unrepaired" in candidate.stem.lower():
            continue
        if _is_valid_pdf(candidate):
            return candidate
    return None


def has_valid_pdf(folder: Path) -> bool:
    return _folder_pdf_path(Path(folder)) is not None


def _meta_matches_signature(meta: dict, sig: str) -> bool:
    if not sig:
        return True
    row = meta.get("list_row")
    if isinstance(row, list) and len(row) >= 5:
        return volume_signature(row[1], row[2], row[3], row[4]) == sig
    sig_parts = sig.split("|")
    sig_year = sig_parts[1].strip() if len(sig_parts) >= 2 else ""
    meta_year = str(meta.get("presentation_year") or "").strip()
    if sig_year and meta_year:
        return meta_year == sig_year
    return not sig_year


_DEED_FOLDER_RE = re.compile(r"^deed_(.+)_(\d+)_vol([^/\\]+)$")


def find_existing_deed(
    out_dir: Path,
    sig: str,
    deed_no: str,
    *,
    volume_year: str | None = None,
    volume_id: str | None = None,
) -> tuple[Path, Path] | None:
    """Return (folder, pdf_path) when a valid PDF for `(sig, deed_no)` already exists locally.

    Matches `deed_<no>_<year>_vol<vol_id>/<vol_id>_<no>_<year>.pdf` using deed number and
    volume year even when the portal's internal `vol_id` is not yet known or differs from
    `volume_no`. If `meta.json` records a `list_row`, it must still match `sig`.
    """
    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return None
    sig_parts = sig.split("|") if sig else []
    target_year = (volume_year or (sig_parts[1] if len(sig_parts) >= 2 else "") or "").strip()
    target_vol_id = str(volume_id).strip() if volume_id is not None and str(volume_id).strip() else ""

    for folder in sorted(out_dir.glob("deed_*")):
        if not folder.is_dir():
            continue
        meta_path = folder / "meta.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = None
            if isinstance(meta, dict):
                if not _same_deed_no(meta.get("doct_no"), deed_no):
                    continue
                if target_year and str(meta.get("presentation_year") or "").strip() != target_year:
                    continue
                if target_vol_id and str(meta.get("volume_id") or "").strip() != target_vol_id:
                    continue
                if not _meta_matches_signature(meta, sig):
                    continue
                pdf_path = _folder_pdf_path(folder, meta)
                if pdf_path is not None:
                    return folder, pdf_path
                continue

        m = _DEED_FOLDER_RE.match(folder.name)
        if not m:
            continue
        f_deed, f_year, f_vol = m.group(1), m.group(2), m.group(3)
        if not _same_deed_no(f_deed, deed_no):
            continue
        if target_year and f_year != target_year:
            continue
        if target_vol_id and f_vol != target_vol_id:
            continue
        expected = folder / f"{f_vol}_{f_deed}_{f_year}.pdf"
        if _is_valid_pdf(expected):
            return folder, expected
        fallback = _folder_pdf_path(folder)
        if fallback is not None:
            return folder, fallback
    return None


def _sync_reused_meta(folder: Path, row_cells, status: str, deed_no: str = "", pdf_path: Path | None = None) -> None:
    folder = Path(folder)
    meta_path = folder / "meta.json"
    if not meta_path.is_file():
        m = _DEED_FOLDER_RE.match(folder.name)
        if m:
            f_deed, f_year, f_vol = m.group(1), m.group(2), m.group(3)
            meta = {
                "volume_id": f_vol,
                "doct_no": str(deed_no or f_deed),
                "presentation_year": f_year,
                "list_row": list(row_cells) if row_cells else [],
                "list_status": status,
                "pdf_saved": True,
            }
            try:
                meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            return
        changed = False
        if meta.get("list_status") != status:
            meta["list_status"] = status
            changed = True
        if row_cells and not meta.get("list_row"):
            meta["list_row"] = row_cells
            changed = True
        if not meta.get("pdf_saved"):
            meta["pdf_saved"] = True
            changed = True
        if changed:
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    except (OSError, ValueError):
        pass


def open_deed_form(page, deed_label: str) -> None:
    """Open the deed metadata form on Search Index without re-downloading/overwriting the PDF."""
    try:
        if page.locator("#addVolumeBtn").is_visible():
            return
    except Exception:
        pass
    page.locator("#deed_no").click(timeout=ITEM_TIMEOUT_MS)
    item = page.locator(
        "#deed_suggestions li.list-group-item:visible",
        has_text=re.compile(rf"^\s*{re.escape(str(deed_label))}\s*$"),
    )
    item.wait_for(state="visible", timeout=ITEM_TIMEOUT_MS)
    _select_deed(page, item, str(deed_label))
    _fetch_with_retry(page)


def _is_extraction_failed_state(state, sig: str, deed_label: str) -> bool:
    checker = getattr(state, "is_extraction_failed", None)
    if callable(checker):
        try:
            res = checker(sig, deed_label)
            if isinstance(res, bool):
                return res
        except Exception:
            pass
    data = getattr(state, "data", None)
    if isinstance(data, dict):
        deeds = data.get("deeds", {})
        if isinstance(deeds, dict):
            entry = deeds.get(f"{sig}#{deed_label}")
            return isinstance(entry, dict) and entry.get("status") == "extraction_failed"
    return False


def download_deed_item(page, row_cells, state, sig, status, deed_label: str, *, check_existing: bool = True) -> Outcome:
    """Download a single already-identified `deed_label` from the loaded Search Index list."""
    log(f"Next deed: {deed_label} ({STATUS_NAME[status]})")
    state.mark(sig, deed_label, "in_progress")

    if check_existing:
        existing = find_existing_deed(OUT_DIR, sig, deed_label)
        if existing is not None:
            existing_folder, existing_pdf = existing
            _sync_reused_meta(existing_folder, row_cells, status, deed_no=deed_label, pdf_path=existing_pdf)
            log(f"Deed {deed_label}: PDF already present locally ({existing_pdf}); skipping PDF download")
            return Outcome("deed", deed=deed_label, folder=existing_folder, reused_pdf=True)

    try:
        page.locator("#deed_no").click(timeout=ITEM_TIMEOUT_MS)
        item = page.locator(
            "#deed_suggestions li.list-group-item:visible",
            has_text=re.compile(rf"^\s*{re.escape(deed_label)}\s*$"),
        )
        item.wait_for(state="visible", timeout=ITEM_TIMEOUT_MS)
        folder = _download_selected(page, item, row_cells, status)
        return Outcome("deed", deed=deed_label, folder=folder, reused_pdf=False)
    except SessionLost:
        raise
    except PWTimeout as exc:
        if session_lost(page):
            raise SessionLost() from None
        log(f"Download failed for deed {deed_label}: {exc!r}")
        state.mark(sig, deed_label, "download_failed", repr(exc)[:300])
        return Outcome("failed", deed=deed_label, reason=repr(exc)[:300])
    except Exception as exc:
        if session_lost(page):
            raise SessionLost() from None
        log(f"Download failed for deed {deed_label}: {exc!r}")
        state.mark(sig, deed_label, "download_failed", repr(exc)[:300])
        return Outcome("failed", deed=deed_label, reason=repr(exc)[:300])


def download_next(page, row_cells, state, sig, status, target_deed=None):
    """Load the list for `status`, pick the lowest deed not tried yet (or `target_deed`) and save its PDF.

    Already-downloaded local PDFs are reused without re-downloading from the portal.
    When `state.prefer_existing_pdfs` is True (Batch Stage 1), any unsubmitted deed whose PDF
    already exists locally is selected first before downloading new deeds from the portal.
    Otherwise (Normal Worklist), deeds marked `extraction_failed` run last.

    Outcome kinds: deed, empty, all_tried, failed.
    """
    if session_lost(page):
        raise SessionLost()
    result = reload_list(page, status)
    if not result.ok:
        return Outcome("failed", reason=result.reason)
    if result.empty:
        return Outcome("empty")

    prefer_local = bool(getattr(state, "prefer_existing_pdfs", False))
    if target_deed is not None:
        want = str(target_deed).strip()
        deed_label = next(
            (
                d for d in result.deeds
                if d == want or (d.isdigit() and want.isdigit() and int(d) == int(want))
            ),
            None,
        )
        if deed_label is None:
            return Outcome("empty", reason=f"Deed {want} not present in {STATUS_NAME[status]} list")
        if state.tried(sig, deed_label):
            log(f"Target deed {deed_label} ({STATUS_NAME[status]}) was already tried")
            return Outcome("all_tried", labels=[deed_label], reason=f"deed {deed_label} already tried")
    else:
        untried = [d for d in result.deeds if not state.tried(sig, d)]
        if not untried:
            log(f"Every {STATUS_NAME[status]} deed in this volume was already tried")
            return Outcome("all_tried", labels=result.deeds, reason="deeds remain but were already tried")
        if prefer_local:
            local_deeds = [d for d in untried if find_existing_deed(OUT_DIR, sig, d) is not None]
            remote_deeds = [d for d in untried if d not in local_deeds]
            if local_deeds:
                log(
                    f"{STATUS_NAME[status]} list: prioritizing {len(local_deeds)} previously downloaded, "
                    "unsubmitted local PDF deed(s) before downloading new deeds"
                )
            deed_label = (local_deeds + remote_deeds)[0]
        else:
            normal = [d for d in untried if not _is_extraction_failed_state(state, sig, d)]
            deferred = [d for d in untried if _is_extraction_failed_state(state, sig, d)]
            if not normal and deferred:
                log(
                    f"{STATUS_NAME[status]} list: only extraction_failed deed(s) remain ({deferred}); "
                    "processing them at last"
                )
            deed_label = (normal + deferred)[0]

    return download_deed_item(page, row_cells, state, sig, status, deed_label, check_existing=True)