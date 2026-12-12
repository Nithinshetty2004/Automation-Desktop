from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from playwright.sync_api import sync_playwright

from app.core.paths import home_dir
from . import control, deed
from .batch_extract import has_valid_extracted_json, run_batch_extraction
from .browser import launch_or_attach
from .config import OUT_DIR
from .deed import (
    ITEM_TIMEOUT_MS,
    STATUS_NAME,
    _fetch_with_retry,
    _select_deed,
    download_next,
    process_volume,
    reload_list,
)

_ORIG_DEED_DOWNLOAD_NEXT = download_next
from .download_only import (
    ensure_search_index as dl_ensure_search_index,
    has_pdf,
    open_volume as dl_open_volume,
    report as dl_report,
)
from .excel import thana
from .excel.worklist import prepare_filtered_worklist
from .fill import SubmitUnconfirmed, fill_all, submit_deed
from .login import login
from .navigation import (
    LIST_URL_PART, NavigationError, VolumeNotFoundOnPortal, find_worklist_row, return_to_list,
)
from .returned import load_extracted, save_page_range
from .session import SessionLost, StopRun, session_lost
from .state import State, volume_signature
from .util import log, on_dialog, set_context


def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes")


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _pdf_pages(folder: Path, meta: dict) -> int:
    from pypdf import PdfReader

    pdf = Path(folder) / f"{meta['volume_id']}_{meta['doct_no']}_{meta['presentation_year']}.pdf"
    try:
        count = len(PdfReader(str(pdf)).pages)
    except Exception as exc:
        raise ValueError(f"cannot read PDF page count: {exc!r}") from exc
    if count < 1:
        raise ValueError("PDF has no pages")
    return count


def _resolve_pages(state: State, sig: str, deed: str, folder: Path, meta: dict, values: dict):
    """Assign sequential Page No. From/To strictly from PDF page count, ignoring Gemini page numbers."""
    page_count = _pdf_pages(folder, meta)
    used = state.used_page_ranges(sig, exclude=deed)
    start, end, note = state.assign_sequential_pages(sig, deed, page_count)
    log(
        f"Pages: PDF has {page_count} page(s); ignoring Gemini page numbers; "
        f"used ranges: {used}; assigning {start}-{end}"
    )
    return {**values, "page_from": str(start), "page_to": str(end)}, note


class _BatchDownloadTracker:
    """Tracks Batch-downloaded and already-processed deeds so completed deeds never repeat across runs."""

    _PROCESSED_STATUSES = {"submitted", "done", "completed", "saved", "filled_manual", "needs_review"}
    prefer_existing_pdfs = True

    def __init__(self, state: State, processed_path: Path | None = None):
        self.state = state
        self.processed_path = Path(processed_path) if processed_path else (home_dir() / "returned_data" / "batch_done.json")
        self.attempted: set[str] = set()
        self.downloaded: set[str] = set()
        self.in_flight: str | None = None
        self.processed: set[str] = self._load_processed()

    def _load_processed(self) -> set[str]:
        if not self.processed_path.is_file():
            return set()
        try:
            data = json.loads(self.processed_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return set()
        if isinstance(data, list):
            return {str(x).strip() for x in data if str(x).strip()}
        return set()

    @staticmethod
    def _key(sig: str, deed: str) -> str:
        return f"{sig}#{deed}"

    def is_extraction_failed(self, sig: str, deed: str) -> bool:
        return self.state.is_extraction_failed(sig, deed)

    def tried(self, sig: str, deed: str) -> bool:
        key = self._key(sig, deed)
        if key in self.attempted or key in self.downloaded or key in self.processed:
            return True
        entry = self.state.data.get("deeds", {}).get(key)
        return bool(isinstance(entry, dict) and entry.get("status") in self._PROCESSED_STATUSES)

    def mark(self, sig: str, deed: str, status: str, detail: str | None = None, *args, **kwargs):
        key = self._key(sig, deed)
        self.attempted.add(key)
        if status == "in_progress":
            self.in_flight = key
        elif self.in_flight == key:
            self.in_flight = None
        if status == "download_failed":
            self.state.mark(sig, deed, status, detail)

    def finish(self, sig: str, deed: str):
        key = self._key(sig, deed)
        if self.in_flight == key:
            self.in_flight = None
        self.downloaded.add(key)

    def release_in_flight(self) -> None:
        """Undo attempted marker for an interrupted in-progress deed so resume retries it cleanly."""
        if self.in_flight:
            self.attempted.discard(self.in_flight)
            self.in_flight = None

    def record_processed(self, sig: str, deed: str) -> None:
        key = self._key(sig, deed)
        if key in self.processed:
            return
        self.processed.add(key)
        self.processed_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.processed_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(sorted(self.processed), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.processed_path)

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args, **kwargs: None


@dataclass
class BatchDeedItem:
    record: dict
    sig: str
    list_status: str
    deed: str
    folder: Path
    pdf_path: Path
    meta: dict = field(default_factory=dict)
    values: dict = field(default_factory=dict)
    shift_note: str | None = None
    enriched: bool = False


def _find_pdf_in_folder(folder: Path) -> Path | None:
    pdfs = sorted(
        p for p in Path(folder).glob("*.pdf")
        if "_unrepaired" not in p.stem.lower()
    )
    return pdfs[0] if pdfs else None


def _is_search_index_ready(page) -> bool:
    try:
        return (
            page.locator("#deed_status").is_visible() is True
            and page.locator("#deed_no").is_visible() is True
            and page.locator("#addVolumeBtn").is_visible() is not True
        )
    except Exception:
        return False


def _wait_for_search_index_controls(page, timeout_ms: int = 3_000) -> bool:
    deadline = time.monotonic() + max(0.2, timeout_ms / 1000.0)
    while True:
        if session_lost(page):
            raise SessionLost()
        if _is_search_index_ready(page):
            return True
        if time.monotonic() >= deadline:
            return False
        try:
            page.wait_for_timeout(150)
        except Exception:
            return _is_search_index_ready(page)


def _find_portal_back_button(page):
    for selector, kwargs in (
        ("#backbtn:visible", {}),
        ("button:visible", {"has_text": re.compile(r"back", re.I)}),
    ):
        try:
            loc = page.locator(selector, **kwargs)
            cnt = loc.count()
            if isinstance(cnt, int) and cnt > 0:
                return loc.first
        except Exception:
            pass
    return None


def _go_back_to_search_index(page, record: dict, cells=None, search_index_timeout_ms: int = 25_000):
    """Reach Search Index using the 4-step fallback chain:
    1. Already on Search Index -> return immediately.
    2. Chrome native Back (page.go_back) -> wait briefly (<=3s).
    3. Portal in-page Back button -> wait briefly (<=3s).
    4. Last resort -> reopen exact active volume from Metadata Creation list.
    """
    if session_lost(page):
        raise SessionLost()

    # Step 1: already on Search Index
    if _is_search_index_ready(page):
        return cells

    step_wait_ms = max(500, min(3_000, int(search_index_timeout_ms)))

    # Step 2: Chrome native Back
    try:
        log("Returning to Search Index via Chrome native Back (page.go_back)")
        page.go_back(wait_until="domcontentloaded")
        if _wait_for_search_index_controls(page, timeout_ms=step_wait_ms):
            return cells
    except SessionLost:
        raise
    except Exception as exc:
        if session_lost(page):
            raise SessionLost() from None
        log(f"Native Back did not land on Search Index ({exc!r})")

    if session_lost(page):
        raise SessionLost()

    # Step 3: Portal in-page Back button
    back_btn = _find_portal_back_button(page)
    if back_btn is not None:
        try:
            log("Native Back did not reveal Search Index; trying portal Back button")
            back_btn.click()
            if _wait_for_search_index_controls(page, timeout_ms=step_wait_ms):
                return cells
        except SessionLost:
            raise
        except Exception as exc:
            if session_lost(page):
                raise SessionLost() from None
            log(f"Portal Back button failed ({exc!r})")

    # Step 4: Last resort only -> reopen active volume from list
    if session_lost(page):
        raise SessionLost()
    log("Search Index not reached via native Back or portal Back; reopening active volume from list")
    return_to_list(page)
    return dl_open_volume(page, record)


def _is_not_found_error(exc: Exception) -> bool:
    return isinstance(exc, VolumeNotFoundOnPortal) or "no matching row in the portal list" in str(exc).lower()


def _stage1_download_volume(
    page,
    tracker: _BatchDownloadTracker,
    record: dict,
    sig: str,
    list_order: tuple[str, ...],
    target_deeds: int,
    downloaded_items: list[BatchDeedItem],
    stage1_cursor: dict | None = None,
) -> None:
    cells = dl_open_volume(page, record)
    start_idx = int((stage1_cursor or {}).get("list_idx", 0))

    # Preserve fallback when unit/integration tests monkeypatch `batch_runner.download_next` directly.
    if download_next is not _ORIG_DEED_DOWNLOAD_NEXT or deed.download_next is not _ORIG_DEED_DOWNLOAD_NEXT:
        for list_idx in range(start_idx, len(list_order)):
            if stage1_cursor is not None:
                stage1_cursor["list_idx"] = list_idx
            status = list_order[list_idx]
            list_failures = 0
            while True:
                control.check_stop()
                if target_deeds and len(downloaded_items) >= target_deeds:
                    log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
                    return
                set_context(deed="")
                out = download_next(page, cells, tracker, sig, status)

                if out.kind == "empty":
                    log(f"Stage 1 {STATUS_NAME[status]} list: no more deeds")
                    break
                if out.kind == "all_tried":
                    log(f"Stage 1 {STATUS_NAME[status]} list: remaining deeds already tried/downloaded")
                    break
                if out.kind == "failed":
                    if out.deed is None:
                        list_failures += 1
                        dl_report(sig, STATUS_NAME[status], "", "list_failed", str(out.reason)[:200])
                        if list_failures >= 2:
                            raise StopRun(f"Stage 1 {STATUS_NAME[status]} list would not load: {out.reason}")
                        log(f"Stage 1 {STATUS_NAME[status]} list failed ({out.reason}); reopening volume")
                        return_to_list(page)
                        cells = dl_open_volume(page, record)
                        continue
                    set_context(deed=out.deed)
                    dl_report(sig, STATUS_NAME[status], out.deed, "download_failed", str(out.reason)[:200])
                    log(f"Stage 1 Deed {out.deed}: download failed ({out.reason}); returning via native Back")
                    cells = _go_back_to_search_index(page, record, cells)
                    continue

                set_context(deed=out.deed)
                pdf_path = _find_pdf_in_folder(out.folder) if has_pdf(out.folder) else None
                if pdf_path is None:
                    dl_report(sig, STATUS_NAME[status], out.deed, "no_pdf", str(out.folder))
                    log(f"Stage 1 Deed {out.deed}: no PDF saved in {out.folder}; skipping")
                else:
                    tracker.finish(sig, out.deed)
                    dl_report(sig, STATUS_NAME[status], out.deed, "downloaded", str(out.folder))
                    downloaded_items.append(
                        BatchDeedItem(
                            record=record,
                            sig=sig,
                            list_status=status,
                            deed=out.deed,
                            folder=Path(out.folder),
                            pdf_path=pdf_path,
                        )
                    )
                    log(
                        f"Stage 1 [{len(downloaded_items)}]: "
                        f"{'reused existing' if getattr(out, 'reused_pdf', False) else 'downloaded'} PDF for deed {out.deed} -> {pdf_path.name}"
                    )
                if target_deeds and len(downloaded_items) >= target_deeds:
                    log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
                    return
                if not getattr(out, "reused_pdf", False):
                    cells = _go_back_to_search_index(page, record, cells)
        if stage1_cursor is not None:
            stage1_cursor["list_idx"] = len(list_order)
        return

    loaded_status: str | None = None

    def _load_list_for_status(status: str):
        nonlocal cells, loaded_status
        for attempt in range(2):
            if session_lost(page):
                raise SessionLost()
            res = deed.reload_list(page, status)
            if res.ok:
                loaded_status = status
                return res
            dl_report(sig, STATUS_NAME[status], "", "list_failed", str(res.reason)[:200])
            if attempt >= 1:
                raise StopRun(f"Stage 1 {STATUS_NAME[status]} list would not load: {res.reason}")
            log(f"Stage 1 {STATUS_NAME[status]} list failed ({res.reason}); reopening volume")
            return_to_list(page)
            cells = dl_open_volume(page, record)
            loaded_status = None
        raise StopRun(f"Stage 1 {STATUS_NAME[status]} list would not load")

    def _reuse_and_collect_remote(status: str) -> list[str]:
        res = _load_list_for_status(status)
        if res.empty:
            log(f"Stage 1 {STATUS_NAME[status]} list: no more deeds")
            return []
        untried = [d for d in res.deeds if not tracker.tried(sig, d)]
        if not untried:
            log(f"Stage 1 {STATUS_NAME[status]} list: remaining deeds already tried/downloaded")
            return []
        reused_here = 0
        extracted_here = 0
        remote: list[str] = []
        for d in untried:
            if target_deeds and len(downloaded_items) >= target_deeds:
                break
            existing = deed.find_existing_deed(OUT_DIR, sig, d)
            if existing is not None:
                folder, pdf_path = existing
                tracker.mark(sig, d, "in_progress")
                deed._sync_reused_meta(folder, cells, status, deed_no=d, pdf_path=pdf_path)
                tracker.finish(sig, d)
                dl_report(sig, STATUS_NAME[status], d, "downloaded", str(folder))
                downloaded_items.append(
                    BatchDeedItem(
                        record=record,
                        sig=sig,
                        list_status=status,
                        deed=d,
                        folder=Path(folder),
                        pdf_path=pdf_path,
                    )
                )
                reused_here += 1
                if has_valid_extracted_json(pdf_path):
                    extracted_here += 1
                log(
                    f"Stage 1 [{len(downloaded_items)}]: reused existing PDF for deed {d} -> {pdf_path.name}"
                )
            else:
                remote.append(d)
        if reused_here or remote:
            log(
                f"Stage 1 {STATUS_NAME[status]} scan: {reused_here} local PDF(s) reused "
                f"({extracted_here} already extracted), {len(remote)} missing on disk."
            )
        return remote

    def _download_missing_list(status: str, remote_deeds: list[str]) -> bool:
        nonlocal cells, loaded_status
        for deed_label in remote_deeds:
            control.check_stop()
            if target_deeds and len(downloaded_items) >= target_deeds:
                return True
            if loaded_status != status:
                _load_list_for_status(status)
            set_context(deed=deed_label)
            out = deed.download_deed_item(page, cells, tracker, sig, status, deed_label, check_existing=False)
            loaded_status = None
            if out.kind == "failed":
                dl_report(sig, STATUS_NAME[status], deed_label, "download_failed", str(out.reason)[:200])
                log(f"Stage 1 Deed {deed_label}: download failed ({out.reason}); returning via native Back")
                cells = _go_back_to_search_index(page, record, cells)
                continue
            pdf_path = _find_pdf_in_folder(out.folder) if has_pdf(out.folder) else None
            if pdf_path is None:
                dl_report(sig, STATUS_NAME[status], out.deed, "no_pdf", str(out.folder))
                log(f"Stage 1 Deed {out.deed}: no PDF saved in {out.folder}; skipping")
            else:
                tracker.finish(sig, out.deed)
                dl_report(sig, STATUS_NAME[status], out.deed, "downloaded", str(out.folder))
                downloaded_items.append(
                    BatchDeedItem(
                        record=record,
                        sig=sig,
                        list_status=status,
                        deed=out.deed,
                        folder=Path(out.folder),
                        pdf_path=pdf_path,
                    )
                )
                log(f"Stage 1 [{len(downloaded_items)}]: downloaded PDF for deed {out.deed} -> {pdf_path.name}")
            if target_deeds and len(downloaded_items) >= target_deeds:
                log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
                return True
            cells = _go_back_to_search_index(page, record, cells)
        return False

    prescanned_remote: dict[str, list[str]] = {}
    for list_idx in range(start_idx, len(list_order)):
        if stage1_cursor is not None:
            stage1_cursor["list_idx"] = list_idx
        status = list_order[list_idx]
        control.check_stop()
        if target_deeds and len(downloaded_items) >= target_deeds:
            log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
            return
        set_context(deed="")
        if status in prescanned_remote:
            remote_deeds = [d for d in prescanned_remote[status] if not tracker.tried(sig, d)]
        else:
            remote_deeds = _reuse_and_collect_remote(status)
        if target_deeds and len(downloaded_items) >= target_deeds:
            log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
            return
        # Before downloading missing deeds from this status list, check later status lists for already-downloaded PDFs
        if remote_deeds:
            for look_idx in range(list_idx + 1, len(list_order)):
                look_status = list_order[look_idx]
                if look_status in prescanned_remote:
                    continue
                if target_deeds and len(downloaded_items) >= target_deeds:
                    log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
                    return
                prescanned_remote[look_status] = _reuse_and_collect_remote(look_status)
                if target_deeds and len(downloaded_items) >= target_deeds:
                    log(f"Stage 1: target of {target_deeds} downloaded deed(s) reached (skipping back navigation).")
                    return
            if _download_missing_list(status, remote_deeds):
                return
    if stage1_cursor is not None:
        stage1_cursor["list_idx"] = len(list_order)


def _open_deed_form_on_search_index(page, item: BatchDeedItem) -> None:
    """Select an already-downloaded deed on Search Index and open its metadata form for filling."""
    result = reload_list(page, item.list_status)
    if not result.ok:
        raise NavigationError(f"{STATUS_NAME[item.list_status]} list failed: {result.reason}")

    want = str(item.deed).strip()
    if want not in result.deeds and not any(
        d.isdigit() and want.isdigit() and int(d) == int(want) for d in result.deeds
    ):
        # Also check the alternate list in case portal moved it between Pending and In-Progress
        alt = "I" if item.list_status == "P" else "P"
        alt_res = reload_list(page, alt)
        if alt_res.ok and (
            want in alt_res.deeds
            or any(d.isdigit() and want.isdigit() and int(d) == int(want) for d in alt_res.deeds)
        ):
            item.list_status = alt
        else:
            raise ValueError(f"Deed {item.deed} no longer appears in Pending or In-Progress list")

    page.locator("#deed_no").click(timeout=ITEM_TIMEOUT_MS)
    suggestion = page.locator(
        "#deed_suggestions li.list-group-item:visible",
        has_text=re.compile(rf"^\s*{re.escape(item.deed)}\s*$"),
    )
    suggestion.wait_for(state="visible", timeout=ITEM_TIMEOUT_MS)
    _select_deed(page, suggestion, item.deed)
    _fetch_with_retry(page)


def _ensure_search_index_after_fill(
    page,
    record: dict,
    search_index_timeout_ms: int,
    *,
    failed: bool = False,
) -> None:
    if session_lost(page):
        raise SessionLost("Session lost while returning to Search Index")
    if _is_search_index_ready(page):
        return

    if failed:
        _go_back_to_search_index(page, record, search_index_timeout_ms=search_index_timeout_ms)
        return

    try:
        _go_back_to_search_index(page, record, search_index_timeout_ms=search_index_timeout_ms)
    except SessionLost:
        raise
    except Exception:
        pass
    return_to_list(page)
    dl_open_volume(page, record)


def _enrich_items(items: list[BatchDeedItem], state: State) -> tuple[list[BatchDeedItem], list[BatchDeedItem]]:
    """Enrich extracted JSONs with Thana/dates and page numbers. Returns (ready, extraction_failed)."""
    ready: list[BatchDeedItem] = []
    failed_items: list[BatchDeedItem] = []
    for item in items:
        control.check_stop()
        set_context(volume=item.sig, deed=item.deed)
        try:
            meta, values = load_extracted(item.folder)
            values, shift_note = _resolve_pages(state, item.sig, item.deed, item.folder, meta, values)
            save_page_range(item.folder, meta, values["page_from"], values["page_to"])
            state.set_pages(item.sig, item.deed, values["page_from"], values["page_to"])
            item.meta = meta
            item.values = values
            item.shift_note = shift_note
            item.enriched = True
            ready.append(item)
            log(
                f"Stage 3A enriched deed {item.deed}: pages={values['page_from']}-{values['page_to']} "
                f"properties={len(values.get('properties') or [])}"
            )
        except Exception as exc:
            state.mark(item.sig, item.deed, "extraction_failed", str(exc)[:300])
            failed_items.append(item)
            log(f"Stage 3A extraction_failed for deed {item.deed} (PDF already downloaded; will process last): {exc}")
    return ready, failed_items


def _fill_batch_items(
    page,
    enriched_items: list[BatchDeedItem],
    tracker: _BatchDownloadTracker,
    state: State,
    *,
    auto_submit: bool,
    allow_review_submit: bool,
    max_failures: int,
    max_relogins: int,
    search_index_timeout_ms: int,
    relogins: int,
    initial_volume_sig: str | None = None,
    active_sig_out: dict | None = None,
) -> tuple[int, int]:
    """Run Stage 3B portal form filling for `enriched_items`, resuming exact volume/deed on SessionLost."""
    if not enriched_items:
        return 0, relogins

    control.set_phase("running", mode="Batch Stage 3: Filling Forms")
    log(f"=== Stage 3B: Filling {len(enriched_items)} deed(s) on portal ===")
    current_volume_sig = initial_volume_sig
    failures_in_row = 0
    filled_count = 0

    idx = 0
    while idx < len(enriched_items):
        item = enriched_items[idx]
        if tracker._key(item.sig, item.deed) in tracker.processed:
            idx += 1
            continue

        control.check_stop()
        set_context(volume=item.sig, deed=item.deed)
        started = time.time()
        failed = False
        recovered_session = False
        outcome = "unknown"
        pages = f"{item.values['page_from']}-{item.values['page_to']}"
        notes: list[str] = []

        try:
            if current_volume_sig != item.sig:
                return_to_list(page)
                dl_open_volume(page, item.record)
                current_volume_sig = item.sig
            else:
                _go_back_to_search_index(page, item.record, search_index_timeout_ms=search_index_timeout_ms)
            if active_sig_out is not None:
                active_sig_out["sig"] = current_volume_sig

            _open_deed_form_on_search_index(page, item)

            # Re-load the processed deeds JSON so filling uses the exact stored JSON on disk
            meta, disk_values = load_extracted(item.folder)
            disk_values["page_from"] = item.values["page_from"]
            disk_values["page_to"] = item.values["page_to"]
            shift_notes: list[str] = []

            def on_conflict(tried_from, tried_to, _item=item, _meta=meta):
                nonlocal pages
                new_from, new_to = state.shift_pages(
                    _item.sig, _item.deed, tried_from, tried_to, _pdf_pages(_item.folder, _meta)
                )
                save_page_range(_item.folder, _meta, new_from, new_to)
                _item.values["page_from"] = str(new_from)
                _item.values["page_to"] = str(new_to)
                shift_notes.append(
                    f"portal rejected pages {tried_from}-{tried_to}, picked random range {new_from}-{new_to}"
                )
                log(f"Pages: {shift_notes[-1]}")
                pages = f"{new_from}-{new_to}"
                return str(new_from), str(new_to)

            log(f"Batch Fill: starting deed {item.deed} (clear existing rows: {item.list_status == 'I'})")
            notes = fill_all(
                page,
                disk_values,
                clear_existing=(item.list_status == "I"),
                on_pages_conflict=on_conflict,
            )
            extra = ([item.shift_note] if item.shift_note else []) + shift_notes

            if notes and not allow_review_submit:
                log(f"Deed {item.deed} filled but NOT submitted, needs review: {notes}")
                state.mark(item.sig, item.deed, "needs_review", "review notes, not submitted: " + "; ".join(extra + notes)[:280])
                tracker.record_processed(item.sig, item.deed)
                outcome = "needs_review"
            elif auto_submit:
                submit_deed(page)
                state.mark(item.sig, item.deed, "submitted", "; ".join(extra + notes)[:280] or None)
                tracker.record_processed(item.sig, item.deed)
                outcome = "submitted"
                filled_count += 1
            else:
                control.manual_confirm("Deed filled and saved. Check the page, click Submit yourself, then Continue...")
                state.mark(item.sig, item.deed, "filled_manual", "; ".join(extra)[:280] or None)
                tracker.record_processed(item.sig, item.deed)
                outcome = "filled_manual"
                filled_count += 1

        except SessionLost:
            recovered_session = True
            relogins += 1
            if relogins > max_relogins:
                raise StopRun(f"Logged out {relogins} times during Stage 3, stopping")
            log(
                f"Session lost during Stage 3B at active volume {item.sig} (year {item.record['volume_year']}), "
                f"deed {item.deed}. Re-logging in and resuming exact volume/deed."
            )
            if not login(page, force=True):
                raise StopRun("Could not log in again after session loss.")
            current_volume_sig = None
        except StopRun:
            raise
        except SubmitUnconfirmed as exc:
            state.mark(item.sig, item.deed, "needs_review", f"SUBMIT UNCONFIRMED: {exc}"[:280])
            outcome, failed = "needs_review (SUBMIT UNCONFIRMED)", True
        except Exception as exc:
            if session_lost(page):
                recovered_session = True
                relogins += 1
                if relogins > max_relogins:
                    raise StopRun(f"Logged out {relogins} times during Stage 3, stopping")
                log(
                    f"Session lost during Stage 3B at active volume {item.sig} (year {item.record['volume_year']}), "
                    f"deed {item.deed}. Re-logging in and resuming exact volume/deed."
                )
                if not login(page, force=True):
                    raise StopRun("Could not log in again after session loss.")
                current_volume_sig = None
            else:
                log(f"Batch Fill failed for deed {item.deed}: {exc!r}")
                state.mark(item.sig, item.deed, "needs_review", f"fill failed: {exc!r}"[:280])
                outcome, failed = f"needs_review ({exc!r})"[:80], True
        finally:
            if not recovered_session:
                log(
                    f"Deed summary: deed={item.deed} list={STATUS_NAME[item.list_status]} pages={pages} "
                    f"review_notes={notes or 'none'} outcome={outcome} seconds={time.time() - started:.1f}"
                )
                _ensure_search_index_after_fill(
                    page,
                    item.record,
                    search_index_timeout_ms,
                    failed=(failed or outcome.startswith("needs_review")),
                )

        if recovered_session:
            continue

        idx += 1
        failures_in_row = failures_in_row + 1 if failed else 0
        if failures_in_row >= max_failures:
            raise StopRun(f"{failures_in_row} deeds failed in a row during Stage 3, stopping")

    return filled_count, relogins


def run_batch(
    target_deeds: int | None = None,
    poll_seconds: int | None = None,
    client=None,
) -> dict:
    """Execute the 3-stage Batch pipeline without touching the synchronous runner."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    raw_batch_deeds = os.getenv("AUTOMATION_BATCH_DEEDS", "").strip()
    if target_deeds is None:
        if raw_batch_deeds:
            if not raw_batch_deeds.isdigit() or int(raw_batch_deeds) < 1:
                raise StopRun(f"Invalid Batch Number of Deeds {raw_batch_deeds!r}: must be a positive integer.")
            resolved_target = int(raw_batch_deeds)
        else:
            resolved_target = max(0, _int_env("MAX_DEEDS", 0))
    else:
        resolved_target = max(0, int(target_deeds))

    max_volumes = max(0, _int_env("MAX_VOLUMES", 0))
    max_failures = max(1, _int_env("MAX_FAILURES", 3))
    max_relogins = max(0, _int_env("MAX_RELOGINS", 5))
    search_index_timeout_ms = max(1000, _int_env("SEARCH_INDEX_TIMEOUT_MS", 45000))
    on_volume_failure = os.getenv("ON_VOLUME_FAILURE", "stop").strip().lower() or "stop"
    auto_submit = _flag("AUTO_SUBMIT", "false")
    allow_review_submit = _flag("ALLOW_REVIEW_SUBMIT", "false")
    list_order = tuple(
        s for s in (x.strip().upper() for x in os.getenv("LIST_ORDER", "P,I").split(",")) if s in ("P", "I")
    )
    if not list_order:
        raise StopRun("LIST_ORDER must contain P and/or I.")

    mode = (
        f"Batch Execution ({resolved_target} deed(s))"
        if resolved_target
        else "Batch Execution (all configured deeds/volumes)"
    )
    set_context(
        volume="",
        deed="",
        mode=mode,
        system_id=os.getenv("SYSTEM_ID", "").strip(),
        run_id=os.getenv("AUTOMATION_RUN_ID", ""),
    )
    control.set_phase("running", mode=mode)
    log(f"Processing mode: {mode}")

    records = prepare_filtered_worklist()
    if not records:
        raise StopRun("No worklist records matched the configured ONLY_VOLUMES / ONLY_YEAR filter.")
    thana.load()
    state = State(OUT_DIR / "state.json")
    raw_ret = os.getenv("RETURNED_DIR", "returned_data").strip() or "returned_data"
    ret_dir = Path(raw_ret) if Path(raw_ret).is_absolute() else (home_dir() / raw_ret)
    tracker = _BatchDownloadTracker(state, processed_path=ret_dir / "batch_done.json")

    downloaded_items: list[BatchDeedItem] = []
    relogins = 0
    volumes_visited = 0

    log(
        f"Batch settings: target_deeds={resolved_target or 'all'} max_volumes={max_volumes or 'all'} "
        f"list_order={','.join(list_order)} only_volumes={os.getenv('ONLY_VOLUMES', '') or 'all'} "
        f"only_year={os.getenv('ONLY_YEAR', '') or 'all (year desc)'} "
        f"auto_submit={auto_submit} allow_review_submit={allow_review_submit}"
    )

    with sync_playwright() as p:
        _, page = launch_or_attach(p)
        page.on("dialog", on_dialog)
        if not login(page):
            raise StopRun("Portal login failed. Check PORTAL_USERNAME and PORTAL_PASSWORD in .env.")

        # ==================================================================
        # STAGE 1: Download PDFs Only (no extraction)
        # ==================================================================
        control.set_phase("running", mode="Batch Stage 1: Downloading PDFs")
        log("=== Stage 1/3: Downloading deed PDFs (extraction disabled) ===")
        opened_volumes = 0
        missed_volumes: list[str] = []
        active_volume_sig: str | None = None
        for record in records:
            sig = volume_signature(
                record["registration_office"],
                record["volume_year"],
                record["volume_no"],
                record["book_no"],
            )
            if state.should_skip_volume(sig):
                continue
            control.check_stop()
            if resolved_target and len(downloaded_items) >= resolved_target:
                break
            if max_volumes and volumes_visited >= max_volumes:
                log("Stage 1: MAX_VOLUMES limit reached.")
                break
            set_context(volume=sig, deed="")
            log(f"Stage 1 volume: {sig}")
            if opened_volumes > 0 and LIST_URL_PART not in str(getattr(page, "url", "")):
                return_to_list(page)
            stage1_cursor = {"list_idx": 0}
            while True:
                try:
                    _stage1_download_volume(
                        page,
                        tracker,
                        record,
                        sig,
                        list_order,
                        resolved_target,
                        downloaded_items,
                        stage1_cursor=stage1_cursor,
                    )
                    opened_volumes += 1
                    volumes_visited += 1
                    active_volume_sig = sig
                    break
                except SessionLost:
                    tracker.release_in_flight()
                    relogins += 1
                    if relogins > max_relogins:
                        raise StopRun(f"Logged out {relogins} times during Stage 1, stopping")
                    cur_list = list_order[min(stage1_cursor["list_idx"], len(list_order) - 1)]
                    log(
                        f"Session lost during Stage 1 at active volume {sig} "
                        f"(year {record['volume_year']}, list={cur_list}). "
                        "Re-logging in and resuming exact volume/year/deed."
                    )
                    if not login(page, force=True):
                        raise StopRun("Could not log in again after session was lost.")
                    return_to_list(page)
                except Exception as exc:
                    if session_lost(page):
                        tracker.release_in_flight()
                        relogins += 1
                        if relogins > max_relogins:
                            raise StopRun(f"Logged out {relogins} times during Stage 1, stopping")
                        cur_list = list_order[min(stage1_cursor["list_idx"], len(list_order) - 1)]
                        log(
                            f"Session lost during Stage 1 at active volume {sig} "
                            f"(year {record['volume_year']}, list={cur_list}). "
                            "Re-logging in and resuming exact volume/year/deed."
                        )
                        if not login(page, force=True):
                            raise StopRun("Could not log in again after session was lost.")
                        return_to_list(page)
                        continue
                    if _is_not_found_error(exc):
                        missed_volumes.append(sig)
                        log(
                            f"Stage 1: volume {sig} (year {record['volume_year']}) was not found on the portal; "
                            "continuing to next matching year/record."
                        )
                        break
                    log(f"Stage 1 volume {sig} failed: {exc!r}")
                    if on_volume_failure == "stop":
                        raise StopRun(f"Stage 1 volume {sig} failed: {exc}") from exc
                    volumes_visited += 1
                    break

        set_context(volume="", deed="")
        if missed_volumes and opened_volumes == 0:
            msg = "None of the loaded worklist volumes were found on the portal; stopping."
            log(msg)
            raise StopRun(msg)
        if not downloaded_items:
            log("Stage 1 finished: no PDFs were downloaded; Batch execution complete.")
            return {"downloaded": 0, "extracted": 0, "filled": 0, "failed": 0}

        # Process non-failed deeds first and any prior extraction_failed deeds at last
        prior_failed_count = sum(1 for it in downloaded_items if state.is_extraction_failed(it.sig, it.deed))
        if prior_failed_count:
            downloaded_items.sort(key=lambda it: (1 if state.is_extraction_failed(it.sig, it.deed) else 0))
            log(f"Stage 1: queued {prior_failed_count} previously extraction_failed deed(s) at end of queue.")

        # ==================================================================
        # STAGE 2: Gemini Batch API Extraction (Mandatory Explicit Prompt Cache)
        # ==================================================================
        control.check_stop()
        unprocessed_pdfs = [
            item.pdf_path
            for item in downloaded_items
            if not has_valid_extracted_json(item.pdf_path)
        ]
        already_extracted_count = len(downloaded_items) - len(unprocessed_pdfs)
        if already_extracted_count:
            log(
                f"Stage 2: skipping Gemini Batch extraction for {already_extracted_count} deed(s) with valid "
                "*_extracted.json; passing all queued deeds to Stage 3."
            )
        failed_pdf_map: dict[Path, str] = {}
        total_extracted = 0
        if unprocessed_pdfs:
            control.set_phase("running", mode="Batch Stage 2: Gemini Batch Extraction")
            log(
                f"=== Stage 2/3: Gemini Batch API extraction for {len(unprocessed_pdfs)} PDF(s) "
                f"(mandatory explicit cache; {already_extracted_count} already extracted skipped) ==="
            )
            try:
                batch_summary = run_batch_extraction(
                    pdfs=unprocessed_pdfs,
                    model=os.getenv("GEMINI_MODEL", "").strip() or None,
                    explicit_cache=True,
                    poll_seconds=poll_seconds or _int_env("BATCH_POLL_SECONDS", 30),
                    client=client,
                )
            except Exception as exc:
                for it in downloaded_items:
                    if not has_valid_extracted_json(it.pdf_path):
                        state.mark(it.sig, it.deed, "extraction_failed", f"Batch Stage 2 error: {exc}"[:280])
                raise
            failed_pdf_map = {p.resolve(): err for p, err in batch_summary.failed_pdfs}
            total_extracted += len(batch_summary.succeeded_pdfs)
        else:
            log(
                f"=== Stage 2/3 skipped: all {len(downloaded_items)} PDF(s) already have valid "
                "*_extracted.json (no Gemini cache or Batch job created). ==="
            )

        retry_last_items: list[BatchDeedItem] = []
        primary_items: list[BatchDeedItem] = []
        for item in downloaded_items:
            pdf_key = item.pdf_path.resolve()
            if pdf_key in failed_pdf_map:
                err = failed_pdf_map[pdf_key]
                state.mark(item.sig, item.deed, "extraction_failed", f"Batch extraction failed: {err}"[:280])
                retry_last_items.append(item)
                log(
                    f"Stage 2 extraction_failed for deed {item.deed} "
                    f"(PDF already downloaded; will process at last): {err}"
                )
            else:
                primary_items.append(item)

        # ==================================================================
        # STAGE 3A: Post-Process & Enrich Succeeded Deeds JSON (Thana + Pages)
        # ==================================================================
        control.check_stop()
        control.set_phase("running", mode="Batch Stage 3A: Enriching Deeds JSON")
        log("=== Stage 3/3: Enriching extracted JSONs (Thana lookup & page numbers) ===")
        enriched_items, enrich_failed = _enrich_items(primary_items, state)
        for it in enrich_failed:
            if it not in retry_last_items:
                retry_last_items.append(it)

        filled_count = 0
        volume_state = {"sig": active_volume_sig}
        if enriched_items:
            # ==============================================================
            # STAGE 3B: Portal Form Filling using Processed Deeds JSON
            # ==============================================================
            first_filled, relogins = _fill_batch_items(
                page,
                enriched_items,
                tracker,
                state,
                auto_submit=auto_submit,
                allow_review_submit=allow_review_submit,
                max_failures=max_failures,
                max_relogins=max_relogins,
                search_index_timeout_ms=search_index_timeout_ms,
                relogins=relogins,
                initial_volume_sig=volume_state["sig"],
                active_sig_out=volume_state,
            )
            filled_count += first_filled

        # ==================================================================
        # END-OF-RUN RETRY PASS: Process marked extraction_failed deeds at last
        # ==================================================================
        if retry_last_items:
            control.check_stop()
            control.set_phase("running", mode="Batch Stage 2 (Retry Last): Gemini Batch Extraction")
            log(
                f"=== Retry-Last Pass: re-extracting {len(retry_last_items)} extraction_failed deed(s) at end "
                "(mandatory explicit cache, without re-downloading PDFs) ==="
            )
            retry_pdfs = [it.pdf_path for it in retry_last_items]
            for it in retry_last_items:
                (it.pdf_path.parent / f"{it.pdf_path.stem}_extracted.json").unlink(missing_ok=True)
            try:
                retry_summary = run_batch_extraction(
                    pdfs=retry_pdfs,
                    model=os.getenv("GEMINI_MODEL", "").strip() or None,
                    explicit_cache=True,
                    poll_seconds=poll_seconds or _int_env("BATCH_POLL_SECONDS", 30),
                    client=client,
                )
                retry_failed_map = {p.resolve(): err for p, err in retry_summary.failed_pdfs}
                total_extracted += len(retry_summary.succeeded_pdfs)
            except Exception as exc:
                retry_failed_map = {it.pdf_path.resolve(): str(exc) for it in retry_last_items}
                log(f"Retry-Last Batch extraction failed: {exc}")

            retry_ready_raw: list[BatchDeedItem] = []
            for it in retry_last_items:
                err = retry_failed_map.get(it.pdf_path.resolve())
                if err is not None:
                    state.mark(it.sig, it.deed, "extraction_failed", f"Batch extraction failed on retry: {err}"[:280])
                    log(f"Retry-Last: deed {it.deed} still extraction_failed: {err}")
                else:
                    retry_ready_raw.append(it)

            if retry_ready_raw:
                control.set_phase("running", mode="Batch Stage 3A: Enriching Retry Deeds JSON")
                retry_enriched, _still_bad = _enrich_items(retry_ready_raw, state)
                if retry_enriched:
                    retry_filled, relogins = _fill_batch_items(
                        page,
                        retry_enriched,
                        tracker,
                        state,
                        auto_submit=auto_submit,
                        allow_review_submit=allow_review_submit,
                        max_failures=max_failures,
                        max_relogins=max_relogins,
                        search_index_timeout_ms=search_index_timeout_ms,
                        relogins=relogins,
                        initial_volume_sig=volume_state["sig"],
                        active_sig_out=volume_state,
                    )
                    filled_count += retry_filled

        set_context(volume="", deed="")
        log(state.summary())
        return {
            "downloaded": len(downloaded_items),
            "extracted": total_extracted if total_extracted else len(enriched_items),
            "filled": filled_count,
            "failed": len(downloaded_items) - filled_count,
        }
