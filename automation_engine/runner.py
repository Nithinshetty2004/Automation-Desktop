import os
import time
from pathlib import Path
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from app.core.deed_lookup import DeedLookupError, find_deed_hint, parse_deed_no
from app.core.paths import home_dir
from . import control
from .excel import thana
from .excel.worklist import prepare_worklist
from .browser import launch_or_attach
from .config import OUT_DIR
from .deed import STATUS_NAME, download_next, has_valid_pdf, open_deed_form, process_volume, reload_list
from .extract import ExtractionError, ensure_extracted
from .fill import SubmitUnconfirmed, fill_all, submit_deed
from .login import login
from .navigation import LIST_URL_PART, NavigationError, find_worklist_row, return_to_list
from .returned import load_extracted, save_page_range
from .session import SessionLost, StopRun, session_lost
from .state import State, volume_signature
from .util import log, on_dialog, set_context


def _flag(name, default):
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes")


_RAW_RET = os.getenv("RETURNED_DIR", "returned_data").strip() or "returned_data"
RETURNED_DIR = Path(_RAW_RET) if Path(_RAW_RET).is_absolute() else (home_dir() / _RAW_RET)
AUTO_SUBMIT = _flag("AUTO_SUBMIT", "false")
ALLOW_REVIEW_SUBMIT = _flag("ALLOW_REVIEW_SUBMIT", "false")  # submit even when fields were matched loosely
MAX_DEEDS = int(os.getenv("MAX_DEEDS", "1"))  # 0 means no limit
MAX_VOLUMES = int(os.getenv("MAX_VOLUMES", "0"))  # 0 means no limit
MAX_FAILURES = int(os.getenv("MAX_FAILURES", "3"))
MAX_RELOGINS = int(os.getenv("MAX_RELOGINS", "5"))
VOLUME_ATTEMPTS = max(1, int(os.getenv("VOLUME_ATTEMPTS", "3")))  # tries per volume for portal/navigation trouble
NOT_FOUND_ATTEMPTS = max(1, int(os.getenv("NOT_FOUND_ATTEMPTS", "2")))  # searches before "no matching row" is final
SEARCH_INDEX_TIMEOUT_MS = int(os.getenv("SEARCH_INDEX_TIMEOUT_MS", "45000"))
ON_VOLUME_FAILURE = os.getenv("ON_VOLUME_FAILURE", "stop").strip().lower()  # stop | continue
ONLY_VOLUMES = [s.strip() for s in os.getenv("ONLY_VOLUMES", "").split(",") if s.strip()]
bad = [s for s in ONLY_VOLUMES if not s.isdigit()]
if bad:
    raise SystemExit(f"ONLY_VOLUMES must be volume numbers separated by commas, for example '1,5,12'. Bad values: {bad}")
ONLY_VOLUMES = [str(int(s)) for s in ONLY_VOLUMES]  # '01' -> '1'
if ON_VOLUME_FAILURE not in ("stop", "continue"):
    raise SystemExit("ON_VOLUME_FAILURE must be 'stop' or 'continue'")

LIST_ORDER = tuple(s for s in (x.strip().upper() for x in os.getenv("LIST_ORDER", "P,I").split(",")) if s in ("P", "I"))
if not LIST_ORDER:
    raise SystemExit("LIST_ORDER must contain P and/or I, for example 'P,I' or 'I'")

def _wanted(record):
    """True when ONLY_VOLUMES is unset, or the record's volume number is listed."""
    if not ONLY_VOLUMES:
        return True
    vol = str(record["volume_no"]).strip()
    return (str(int(vol)) if vol.isdigit() else vol) in ONLY_VOLUMES


class VolumeRetry(RuntimeError):
    """The volume could not be worked right now. The caller retries it instead of parking it."""

    def __init__(self, reason, not_found=False):
        super().__init__(reason)
        self.reason = reason
        self.not_found = not_found


class Counters:
    def __init__(self):
        self.deeds = 0
        self.volumes = 0
        self.failures_in_row = 0

    def deed_cap_reached(self):
        return bool(MAX_DEEDS) and self.deeds >= MAX_DEEDS

    def note(self, failed):
        self.failures_in_row = self.failures_in_row + 1 if failed else 0
        if self.failures_in_row >= MAX_FAILURES:
            raise StopRun(f"{self.failures_in_row} deeds failed in a row, stopping")


def _screenshot(page):
    try:
        path = OUT_DIR / "debug.png"
        path.write_bytes(page.screenshot())
        log(f"Screenshot saved: {path}")
    except Exception:
        pass


def _on_search_index(page):
    try:
        return page.locator("#deed_status").is_visible() and not page.locator("#addVolumeBtn").is_visible()
    except Exception:
        return False


def _on_worklist(page):
    try:
        return LIST_URL_PART in page.url and page.locator("#searchInput").is_visible()
    except Exception:
        return False


def _reopen(page, record):
    """Back to the list, find the volume again and open its Search Index page."""
    log("Reopening the volume from the list")
    return_to_list(page)
    row, cells = find_worklist_row(page, record)
    if row is None:
        raise NavigationError("volume was not found again after reopening")
    out = process_volume(page, row)
    if out.kind != "ready":
        raise NavigationError(out.reason)
    return cells

def _ensure_search_index(page, record, cells, failed=False):
    """After a deed: stay put if on Search Index.
    For failed deed recovery, use browser go_back(wait_until='domcontentloaded') to return directly
    to Search Index, falling back to reopening only if go_back fails."""
    if _on_search_index(page):
        log("On Search Index, continuing with the next deed (no reopen)")
        return cells
    if failed:
        try:
            log("Failed deed recovery: using Chrome native Back (page.go_back) to return to Search Index")
            page.go_back(wait_until="domcontentloaded")
            page.locator("#deed_status").wait_for(state="visible", timeout=SEARCH_INDEX_TIMEOUT_MS)
            page.locator("#deed_no").wait_for(state="visible", timeout=SEARCH_INDEX_TIMEOUT_MS)
            if _on_search_index(page):
                log("On Search Index after native Back, continuing with the next deed")
                return cells
        except Exception as exc:
            log(f"Native Back failed to reach Search Index ({exc!r}); falling back to reopening volume")
        return _reopen(page, record)

    try:
        if page.locator("#addVolumeBtn").is_visible():
            log("Deed form still open; using its Back button")
            back = page.locator("#backbtn:visible")
            (back.first if back.count() else page.locator("button:visible", has_text="Back").first).click()
        # Poll both outcomes so whichever page loads first is acted on at once,
        # instead of waiting the full timeout for a Search Index that never comes.
        deadline = time.monotonic() + SEARCH_INDEX_TIMEOUT_MS / 1000
        while time.monotonic() < deadline:
            if _on_search_index(page):
                log("On Search Index, continuing with the next deed (no reopen)")
                return cells
            if _on_worklist(page):
                log("Back returned to the volume list; reopening the volume")
                return _reopen(page, record)
            page.wait_for_timeout(250)
        raise PWTimeout(f"neither Search Index nor the volume list appeared in {SEARCH_INDEX_TIMEOUT_MS}ms")
    except PWTimeout as exc:
        log(
            f"Search Index not reached within {SEARCH_INDEX_TIMEOUT_MS}ms "
            f"({exc.__class__.__name__}); reopening the volume from the list"
        )
        return _reopen(page, record)

def _pdf_pages(folder, meta):
    from pypdf import PdfReader

    pdf = Path(folder) / f"{meta['volume_id']}_{meta['doct_no']}_{meta['presentation_year']}.pdf"
    try:
        count = len(PdfReader(str(pdf)).pages)
    except Exception as exc:
        raise ValueError(f"cannot read PDF page count: {exc!r}") from exc
    if count < 1:
        raise ValueError("PDF has no pages")
    return count


def _resolve_pages(state, sig, deed, folder, meta, values):
    """Assign sequential Page No. From/To strictly from PDF page count, ignoring Gemini page numbers."""
    page_count = _pdf_pages(folder, meta)
    used = state.used_page_ranges(sig, exclude=deed)
    start, end, note = state.assign_sequential_pages(sig, deed, page_count)
    log(
        f"Pages: PDF has {page_count} page(s); ignoring Gemini page numbers; "
        f"used ranges: {used}; assigning {start}-{end}"
    )
    return {**values, "page_from": str(start), "page_to": str(end)}, note


def _summary(deed, list_status, pages, notes, outcome, started):
    log(
        f"Deed summary: deed={deed} list={STATUS_NAME[list_status]} pages={pages} "
        f"review_notes={notes or 'none'} outcome={outcome} seconds={time.time() - started:.1f}"
    )


def _handle_deed(page, state, sig, out, list_status):
    """Extract, fill and submit one downloaded deed. Returns True when it counts as a failure."""
    deed, folder = out.deed, out.folder
    started = time.time()
    pages, notes, outcome, failed = None, [], "unknown", False
    try:
        try:
            meta, values = load_extracted(folder)
            log(f"Extraction: using existing JSON for deed {deed}")
        except FileNotFoundError:
            log(f"Extraction: no JSON for deed {deed}, running the processor")
            t = time.time()
            ensure_extracted(folder)
            log(f"Extraction: processor finished in {time.time() - t:.1f}s")
            meta, values = load_extracted(folder)

        values, shift_note = _resolve_pages(state, sig, deed, folder, meta, values)
        pages = f"{values['page_from']}-{values['page_to']}"
        save_page_range(folder, meta, values["page_from"], values["page_to"])
        state.set_pages(sig, deed, values["page_from"], values["page_to"])
        if getattr(out, "reused_pdf", False):
            log(f"Deed {deed}: opening portal form to fill using existing local PDF")
            open_deed_form(page, deed)
        shift_notes = []
        def on_conflict(tried_from, tried_to):
            nonlocal pages
            new_from, new_to = state.shift_pages(sig, deed, tried_from, tried_to, _pdf_pages(folder, meta))
            save_page_range(folder, meta, new_from, new_to)
            shift_notes.append(
                f"portal rejected pages {tried_from}-{tried_to}, picked random range {new_from}-{new_to}"
            )
            log(f"Pages: {shift_notes[-1]}")
            pages = f"{new_from}-{new_to}"
            return str(new_from), str(new_to)

        t = time.time()
        log(f"Fill: starting deed {deed} (clear existing rows: {list_status == 'I'})")
        notes = fill_all(page, values, clear_existing=(list_status == "I"), on_pages_conflict=on_conflict)
        log(f"Fill: finished in {time.time() - t:.1f}s, review notes: {notes or 'none'}")
        extra = ([shift_note] if shift_note else []) + shift_notes

        if notes and not ALLOW_REVIEW_SUBMIT:
            log(f"Deed {deed} filled but NOT submitted, needs review: {notes}")
            state.mark(sig, deed, "needs_review", "review notes, not submitted: " + "; ".join(extra + notes)[:280])
            outcome = "needs_review (review notes, not submitted)"
        elif AUTO_SUBMIT:
            t = time.time()
            log(f"Submit: starting deed {deed}")
            submit_deed(page)
            log(f"Submit: finished in {time.time() - t:.1f}s")
            state.mark(sig, deed, "submitted", "; ".join(extra + notes)[:280] or None)
            outcome = "submitted"
        else:
            control.manual_confirm("Deed filled and saved. Check the page, click Submit yourself if it is correct, then press Enter... ")
            state.mark(sig, deed, "filled_manual", "; ".join(extra)[:280] or None)
            outcome = "filled_manual"

    except SubmitUnconfirmed as exc:
        log(f"Deed {deed}: submit unconfirmed, parked. Check the portal lists. {exc}")
        _screenshot(page)
        state.mark(sig, deed, "needs_review", "SUBMIT UNCONFIRMED, check portal lists: " + str(exc)[:240])
        outcome, failed = "needs_review (SUBMIT UNCONFIRMED)", True
    except (StopRun, SessionLost):
        outcome = "interrupted (stop or session lost)"
        raise
    except (ExtractionError, ValueError) as exc:
        if has_valid_pdf(folder):
            log(f"Deed {deed} extraction failed (PDF already downloaded); marked extraction_failed to process at last: {exc}")
            state.mark_extraction_failed(sig, deed, str(exc)[:300])
            outcome = f"extraction_failed ({str(exc)[:80]})"
        else:
            log(f"Deed {deed} needs review: {exc}")
            state.mark(sig, deed, "needs_review", str(exc)[:300])
            outcome = f"needs_review ({str(exc)[:80]})"
    except Exception as exc:
        if session_lost(page):
            outcome = "interrupted (session lost)"
            raise SessionLost() from exc
        log(f"Deed {deed} failed: {exc!r}")
        _screenshot(page)
        state.mark(sig, deed, "needs_review", "fill failed: " + repr(exc)[:280])
        outcome, failed = f"needs_review (fill failed: {repr(exc)[:80]})", True
    finally:
        _summary(deed, list_status, pages, notes, outcome, started)
    return failed


def _park(state, sig, detail):
    log(f"Volume parked as needs_review: {detail}")
    state.mark_volume(sig, "needs_review", detail[:300])


def run_volume(page, state, record, sig, counters):
    row, cells = find_worklist_row(page, record)
    if row is None:
        raise VolumeRetry("no matching row in the portal list", not_found=True)
    out = process_volume(page, row)
    if out.kind != "ready":
        raise VolumeRetry(out.reason)
    state.mark_volume(sig, "in_progress")
    last_status_for_deed = {}
    remaining_all_tried = []

    for status in LIST_ORDER:
        while True:
            control.check_stop()
            set_context(deed="")
            if counters.deed_cap_reached():
                log("Deed limit reached; volume paused.")
                state.mark_volume(sig, "paused", "deed limit reached")
                return
            out = download_next(page, cells, state, sig, status)

            if out.kind == "empty":
                log(f"{STATUS_NAME[status]} list is empty, moving on")
                break
            if out.kind == "all_tried":
                if state.has_deferred_extraction_failed(sig):
                    log(f"{STATUS_NAME[status]} list: deferring extraction_failed deed(s) until end of volume")
                    remaining_all_tried.append((status, out.labels))
                    break
                return _park(state, sig, f"{STATUS_NAME[status]} deeds remain but were already tried or parked: {out.labels}")
            if out.kind == "failed":
                if out.deed is None:
                    raise VolumeRetry(f"{STATUS_NAME[status]} list: {out.reason}")
                set_context(deed=out.deed)
                counters.deeds += 1
                counters.note(True)
                cells = _ensure_search_index(page, record, cells, failed=True)
                continue

            last_status_for_deed[out.deed] = status
            set_context(deed=out.deed)
            failed = _handle_deed(page, state, sig, out, status)
            counters.deeds += 1
            counters.note(failed)
            if not _on_search_index(page):
                cells = _ensure_search_index(page, record, cells, failed=True)

    deferred_deeds = state.release_deferred_extraction_failed(sig)
    if deferred_deeds:
        log(f"Volume {sig}: processing {len(deferred_deeds)} extraction_failed deed(s) at last: {deferred_deeds}")
        for def_deed in deferred_deeds:
            control.check_stop()
            if counters.deed_cap_reached():
                log("Deed limit reached before finishing deferred extraction_failed deeds; volume paused.")
                state.mark_volume(sig, "paused", "deed limit reached")
                return
            set_context(deed=def_deed)
            pref = last_status_for_deed.get(def_deed)
            statuses_to_try = (
                (pref, *[s for s in LIST_ORDER if s != pref])
                if pref in LIST_ORDER
                else LIST_ORDER
            )
            def_out = None
            used_status = statuses_to_try[0]
            for st in statuses_to_try:
                def_out = download_next(page, cells, state, sig, st, target_deed=def_deed)
                used_status = st
                if def_out.kind != "empty":
                    break
            if def_out is None or def_out.kind == "empty":
                continue
            if def_out.kind == "all_tried":
                continue
            if def_out.kind == "failed":
                counters.deeds += 1
                counters.note(True)
                cells = _ensure_search_index(page, record, cells, failed=True)
                continue
            failed = _handle_deed(page, state, sig, def_out, used_status)
            counters.deeds += 1
            counters.note(failed)
            if not _on_search_index(page):
                cells = _ensure_search_index(page, record, cells, failed=True)

    if remaining_all_tried and set(LIST_ORDER) != {"P", "I"}:
        st, labels = remaining_all_tried[-1]
        return _park(state, sig, f"{STATUS_NAME[st]} deeds remain but were already tried or parked: {labels}")

    set_context(deed="")
    if set(LIST_ORDER) != {"P", "I"}:
        log(f"Partial run (LIST_ORDER={','.join(LIST_ORDER)}): final check skipped, volume NOT marked completed")
        state.mark_volume(sig, "paused", f"partial run, LIST_ORDER={','.join(LIST_ORDER)}")
        return
    log("Final check: reloading In-Progress and Pending lists")
    in_progress = reload_list(page, "I")
    pending = reload_list(page, "P")
    if in_progress.empty and pending.empty:
        state.mark_volume_done(sig)
        log("Volume completed: Pending and In-Progress lists are both empty.")
    else:
        _park(
            state, sig,
            f"final check not empty: In-Progress ok={in_progress.ok} deeds={in_progress.deeds}; "
            f"Pending ok={pending.ok} deeds={pending.deeds}",
        )


def _recover_for_retry(page, attempt):
    """Wait a little and get back to the list before the volume is tried again."""
    _screenshot(page)
    time.sleep(5 * attempt)
    try:
        return_to_list(page)
    except Exception as exc:
        log(f"Could not return to the list before retrying: {exc!r}")


def _give_up(page, state, sig, exc):
    """Every attempt failed. 'No matching row' is parked; anything else keeps the volume open."""
    if isinstance(exc, VolumeRetry) and exc.not_found:
        return _park(state, sig, exc.reason)
    detail = f"not finished, portal/navigation trouble after {VOLUME_ATTEMPTS} attempts: {exc!r}"[:300]
    _screenshot(page)
    if ON_VOLUME_FAILURE == "stop":
        state.mark_volume(sig, "in_progress", detail)
        raise StopRun(f"Volume {sig} could not be worked after {VOLUME_ATTEMPTS} attempts. {detail}")
    log(f"Volume {sig} left for the next run (paused): {detail}")
    state.mark_volume(sig, "paused", detail)


def _clear_deed_no_from_env():
    """Remove DEED_NO from .env using EnvService once the specific deed is submitted."""
    os.environ.pop("DEED_NO", None)
    home = home_dir()
    env_file = home / ".env"
    if not env_file.is_file():
        return
    try:
        from app.core.applog import AppLogger
        from app.core.env_service import EnvService

        logger = AppLogger(home / "logs" / "app.log", logs_dir=home / "logs", env_path=env_file)
        svc = EnvService(env_path=env_file, backups_dir=home / "backups", logger=logger)
        svc.remove_key("DEED_NO")
    except Exception as exc:
        log(f"WARNING: could not remove DEED_NO from {env_file}: {exc}")


def _run_specific_deed(page, state, records, deed_no, counters):
    """Process a single deed identified by DEED_NO. Returns True if marked submitted."""
    hint = find_deed_hint(deed_no, records, OUT_DIR, RETURNED_DIR)
    if hint is not None:
        sig = hint.volume_signature
        if state.tried(sig, deed_no):
            raise StopRun(
                f"Specific deed {deed_no} in volume {sig} was already processed or reached max attempts."
            )
        candidates = [hint.worklist_record]
        order = (
            (hint.preferred_status, *[s for s in LIST_ORDER if s != hint.preferred_status])
            if hint.preferred_status in LIST_ORDER
            else LIST_ORDER
        )
        log(f"Specific deed {deed_no}: matched volume {sig} from local metadata")
    else:
        candidates = [
            r for r in records
            if state.volume_status(
                volume_signature(r["registration_office"], r["volume_year"], r["volume_no"], r["book_no"])
            ) != "completed"
        ]
        order = LIST_ORDER
        log(f"Specific deed {deed_no}: scanning {len(candidates)} candidate worklist volume(s)")

    if not candidates:
        raise StopRun(f"Specific deed {deed_no}: no candidate worklist volumes found.")

    relogins = 0
    for idx, record in enumerate(candidates):
        sig = volume_signature(
            record["registration_office"], record["volume_year"], record["volume_no"], record["book_no"]
        )
        control.check_stop()
        set_context(volume=sig, deed=deed_no)

        attempt = 0
        while True:
            session_problem = False
            try:
                row, cells = find_worklist_row(page, record)
                if row is None:
                    raise VolumeRetry("no matching row in the portal list", not_found=True)
                out = process_volume(page, row)
                if out.kind != "ready":
                    raise VolumeRetry(out.reason)

                for status in order:
                    control.check_stop()
                    dl = download_next(page, cells, state, sig, status, target_deed=deed_no)
                    if dl.kind == "empty":
                        continue
                    if dl.kind == "all_tried":
                        raise StopRun(
                            f"Specific deed {deed_no} in volume {sig} was already tried ({dl.reason})."
                        )
                    if dl.kind == "failed":
                        if dl.deed is None:
                            raise VolumeRetry(f"{STATUS_NAME[status]} list: {dl.reason}")
                        raise StopRun(f"Specific deed {deed_no} download failed: {dl.reason}")

                    failed = _handle_deed(page, state, sig, dl, status)
                    counters.deeds += 1
                    counters.note(failed)
                    deed_entry = state.data.get("deeds", {}).get(f"{sig}#{dl.deed}", {})
                    outcome_status = deed_entry.get("status", "")
                    submitted_ok = (not failed) and outcome_status in (
                        "submitted", "done", "completed", "saved", "filled_manual"
                    )
                    log(f"Specific deed {deed_no} completed (failed={failed}, status={outcome_status or 'unknown'}).")
                    if submitted_ok:
                        _clear_deed_no_from_env()
                        log(f"Specific deed {deed_no} marked as {outcome_status}; removed DEED_NO from .env.")
                    return submitted_ok

                # Not found in this volume's lists
                if idx + 1 < len(candidates):
                    return_to_list(page)
                break
            except StopRun:
                raise
            except SessionLost:
                session_problem = True
            except Exception as exc:
                if session_lost(page):
                    session_problem = True
                else:
                    attempt += 1
                    limit = NOT_FOUND_ATTEMPTS if getattr(exc, "not_found", False) else VOLUME_ATTEMPTS
                    log(f"Specific deed volume attempt {attempt}/{limit} failed: {exc!r}")
                    if attempt >= limit:
                        if hint is not None:
                            raise StopRun(
                                f"Specific deed {deed_no} could not be accessed in volume {sig}: {exc!r}"
                            ) from exc
                        break
                    _recover_for_retry(page, attempt)
                    continue

            if session_problem:
                relogins += 1
                if relogins > MAX_RELOGINS:
                    raise StopRun(f"Logged out {relogins} times, stopping")
                log("Session lost. Logging in again and retrying specific deed lookup.")
                state.release_in_progress()
                if not login(page, force=True):
                    raise StopRun("Could not log in again after the session was lost.")

    raise StopRun(f"Specific deed {deed_no} was not found in any matching worklist volume.")


def run():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    raw_deed_no = os.getenv("DEED_NO", "")
    try:
        target_deed_no = parse_deed_no(raw_deed_no)
    except DeedLookupError as exc:
        log(f"ERROR: {exc}")
        raise StopRun(str(exc)) from exc

    continue_after_deed = _flag("CONTINUE_AFTER_DEED", "false")
    mode = f"Specific Deed: {target_deed_no}" if target_deed_no else "Normal Worklist"
    set_context(
        volume="",
        deed=target_deed_no or "",
        mode=mode,
        system_id=os.getenv("SYSTEM_ID", "").strip(),
        run_id=os.getenv("AUTOMATION_RUN_ID", ""),
    )
    control.set_phase("running", mode=mode)
    log(f"Processing mode: {mode}")

    state = State(OUT_DIR / "state.json")
    records = prepare_worklist()
    thana.load()
    if ONLY_VOLUMES:
        records = [r for r in records if _wanted(r)]
        log(f"ONLY_VOLUMES={','.join(ONLY_VOLUMES)}: {len(records)} worklist record(s) selected")
        if not records:
            raise SystemExit("ONLY_VOLUMES matched no worklist record. Check the volume numbers.")
    counters = Counters()
    relogins = 0
    log(f"Run settings: AUTO_SUBMIT={AUTO_SUBMIT} ALLOW_REVIEW_SUBMIT={ALLOW_REVIEW_SUBMIT} "
        f"MAX_DEEDS={MAX_DEEDS} MAX_VOLUMES={MAX_VOLUMES} MAX_FAILURES={MAX_FAILURES} "
        f"LIST_ORDER={','.join(LIST_ORDER)} VOLUME_ATTEMPTS={VOLUME_ATTEMPTS} "
        f"SEARCH_INDEX_TIMEOUT_MS={SEARCH_INDEX_TIMEOUT_MS} "
        f"NOT_FOUND_ATTEMPTS={NOT_FOUND_ATTEMPTS} ON_VOLUME_FAILURE={ON_VOLUME_FAILURE} "
        f"DEED_NO={target_deed_no or 'unset'} CONTINUE_AFTER_DEED={continue_after_deed}")

    with sync_playwright() as p:
        _, page = launch_or_attach(p)
        page.on("dialog", on_dialog)
        if not login(page):
            raise StopRun("Portal login failed. Check PORTAL_USERNAME and PORTAL_PASSWORD in .env.")
        try:
            if target_deed_no is not None:
                submitted_ok = _run_specific_deed(page, state, records, target_deed_no, counters)
                if not submitted_ok or not continue_after_deed:
                    if submitted_ok and not continue_after_deed:
                        log("CONTINUE_AFTER_DEED is disabled; stopping after specific deed.")
                    return
                control.check_stop()
                log("Continuing normal worklist processing after specific deed submission.")
                set_context(volume="", deed="", mode="Normal Worklist")
                control.set_phase("running", mode="Normal Worklist")
                try:
                    return_to_list(page)
                except Exception as exc:
                    log(f"Could not return to worklist immediately after specific deed: {exc!r}")

            opened_volumes = 0
            missed_volumes = []
            for record in records:
                sig = volume_signature(
                    record["registration_office"], record["volume_year"], record["volume_no"], record["book_no"]
                )
                if state.should_skip_volume(sig):
                    continue
                control.check_stop()
                if MAX_VOLUMES and counters.volumes >= MAX_VOLUMES:
                    log("Volume limit reached.")
                    break
                if counters.deed_cap_reached():
                    log("Deed limit reached.")
                    break
                counters.volumes += 1
                set_context(volume=sig, deed="")
                log(f"=== Volume {sig} ===")

                attempt = 0
                while True:
                    session_problem = False
                    try:
                        run_volume(page, state, record, sig, counters)
                        opened_volumes += 1
                        break
                    except StopRun:
                        raise
                    except SessionLost:
                        session_problem = True
                    except Exception as exc:
                        if session_lost(page):
                            session_problem = True
                        else:
                            attempt += 1
                            is_not_found = getattr(exc, "not_found", False)
                            limit = NOT_FOUND_ATTEMPTS if is_not_found else VOLUME_ATTEMPTS
                            log(f"Volume attempt {attempt}/{limit} failed: {exc!r}")
                            if attempt >= limit:
                                if is_not_found:
                                    counters.volumes = max(0, counters.volumes - 1)
                                    missed_volumes.append(sig)
                                    log(
                                        f"Volume {sig} (year {record['volume_year']}) was not found on the portal; "
                                        "continuing to next candidate in worklist."
                                    )
                                _give_up(page, state, sig, exc)
                                break
                            _recover_for_retry(page, attempt)
                            continue

                    if session_problem:
                        relogins += 1
                        if relogins > MAX_RELOGINS:
                            raise StopRun(f"Logged out {relogins} times, stopping")
                        log("Session lost. Logging in again and retrying this volume.")
                        state.release_in_progress()
                        if not login(page, force=True):
                            raise StopRun("Could not log in again after the session was lost.")
                set_context(volume="", deed="")

            if missed_volumes and opened_volumes == 0 and counters.deeds == 0:
                msg = "None of the loaded worklist volumes were found on the portal; stopping."
                log(msg)
                raise StopRun(msg)
        finally:
            log(state.summary())