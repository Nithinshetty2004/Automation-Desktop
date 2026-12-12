import difflib
import os
import re

from . import forms as Forms
from playwright.sync_api import TimeoutError as PWTimeout

from .forms import (
    Activity,
    _nonempty_str,
    _suggestions_ready,
    _wait_short_condition,
    choose_option,
    click_and_confirm_write,
    click_save,
    fill_date,
    fill_field,
    fill_property_input,
    open_tab,
    pick_village_progressive_backspace,
    wait_row,
)
from .session import StopRun
from .util import log

# Every deed is a sale. These are the portal's exact option texts, not extracted data.
INSTRUMENT_TYPE = "Sale / Conveyance"
INSTRUMENT_SUB_TYPE = "Sale"
VILLAGE_FUZZY_MIN = 0.6
PARTY_ROWS = "#partydetails tbody tr"
PROPERTY_ROWS = "#propdetails tbody tr"
PARTY_TRASH = "#partydetails tbody tr button:has(em.fa-trash)"
PROPERTY_TRASH = "#propdetails tbody tr button:has(em.fa-trash)"
MAX_PAGE_RETRIES = max(1, int(os.getenv("MAX_PAGE_RETRIES", "3")))

CONFIRM_ALERT = re.compile(r"are you sure|do you want|confirm", re.I)
CREATED_ALERT = re.compile(r"created successfully", re.I)


class SubmitUnconfirmed(StopRun):
    pass


def clean_name(val):
    """Strip trailing code numbers like (4002) to match the portal text."""
    return re.sub(r"\s*\(\d+\)", "", str(val or "")).strip()


def _row_count(page, selector):
    """Data rows only. The empty table still holds one 'No records found' placeholder row."""
    return page.evaluate(
        """sel => [...document.querySelectorAll(sel)]
            .filter(r => !/no records/i.test(r.innerText)).length""",
        selector,
    )


def _check_modify_radio_is_no(page):
    radios = page.locator('input[name="addphysicalstamp"][value="N"]:visible')
    if radios.count() != 1:
        raise RuntimeError(f"Expected one visible 'modify deed details = No' radio, found {radios.count()}")
    if not radios.first.is_checked():
        raise RuntimeError("'Do you want to modify the fetched deed details?' is not set to No")


def _delete_all_rows(page, tab_id, pane_id, rows_sel, trash_sel, what):
    """Delete every saved row through the portal's trash button (util.on_dialog accepts the confirms)."""
    open_tab(page, tab_id, pane_id)
    total = _row_count(page, rows_sel)
    if total == 0:
        log(f"{what}: no saved rows to delete")
        return
    log(f"{what}: deleting {total} saved row(s)...")
    for _ in range(total):
        before = _row_count(page, rows_sel)
        buttons = page.locator(trash_sel)
        if buttons.count() == 0:
            html = page.evaluate(
                "sel => { const r = document.querySelector(sel); return r ? r.outerHTML : ''; }", rows_sel
            )
            raise RuntimeError(f"{what}: no delete button found. First row HTML: {html[:800]}")
        buttons.first.click()
        try:
            page.wait_for_function(
                """([sel, n]) => [...document.querySelectorAll(sel)]
                    .filter(r => !/no records/i.test(r.innerText)).length < n""",
                arg=[rows_sel, before],
                timeout=15_000,
            )
        except PWTimeout:
            raise RuntimeError(f"{what}: row count did not drop below {before} after clicking delete")
    left = _row_count(page, rows_sel)
    if left:
        raise RuntimeError(f"{what}: {left} row(s) still present after deleting")
    log(f"{what}: all saved rows deleted")


def clear_saved(page):
    """Remove saved Party and Property rows so an In-Progress deed is refilled from scratch."""
    _delete_all_rows(page, "nav-profile-tab", "nav-profile", PARTY_ROWS, PARTY_TRASH, "Party")
    _delete_all_rows(page, "nav-property-tab", "nav-property", PROPERTY_ROWS, PROPERTY_TRASH, "Property")


def _selected_text(page, selector):
    return page.evaluate(
        """sel => { const s = document.querySelector(sel);
                    const o = s && s.selectedOptions[0];
                    return o ? o.textContent.trim() : ''; }""",
        selector,
    )


def _select_instrument(page):
    choose_option(page, "#instrumentType", INSTRUMENT_TYPE, "Instrument Type", strict=True)
    page.wait_for_function("document.getElementById('instrumentSubType').options.length > 1", timeout=10_000)
    choose_option(page, "#instrumentSubType", INSTRUMENT_SUB_TYPE, "Instrument Sub-Type", strict=True)
    for selector, expected in (("#instrumentType", INSTRUMENT_TYPE), ("#instrumentSubType", INSTRUMENT_SUB_TYPE)):
        actual = _selected_text(page, selector)
        if actual != expected:
            raise RuntimeError(f"{selector} shows {actual!r} after selecting, expected {expected!r}")


def _fill_index(page, act, values, on_pages_conflict=None):
    log("Filling Index tab...")
    open_tab(page, "nav-home-tab", "nav-home")
    if hasattr(page, "locator"):
        page.locator("#presentation_date").wait_for(state="visible", timeout=10_000)
    fill_date(page, "#presentation_date", "#date_suggestions", values["presentation_date"], "Presentation Date")
    fill_date(page, "#registration_date", "#registration_suggestions", values["registration_date"], "Registration Date")
    _select_instrument(page)
    for retry in range(MAX_PAGE_RETRIES + 1):
        if retry:
            open_tab(page, "nav-home-tab", "nav-home")
            if hasattr(page, "locator"):
                page.locator("#start_page").wait_for(state="visible", timeout=10_000)
        fill_field(page, "#start_page", values["page_from"], "Page No. From")
        fill_field(page, "#end_page", values["page_to"], "Page No. To")
        act.check("Index fields")
        try:
            click_save(
                page,
                act,
                "Index Save",
                url_part="meta-data/v1/request/save",
                pane_sel="#nav-home",
                expect_saved_alert=True,
            )
            return
        except RuntimeError as exc:
            if "already been assigned" not in str(exc).lower() or on_pages_conflict is None:
                raise
            if retry == MAX_PAGE_RETRIES:
                raise RuntimeError(
                    f"Pages still rejected after {MAX_PAGE_RETRIES} shifts (last tried "
                    f"{values['page_from']}-{values['page_to']}): {exc}"
                ) from exc
            new_from, new_to = on_pages_conflict(values["page_from"], values["page_to"])
            log(f"Pages {values['page_from']}-{values['page_to']} rejected by the portal; "
                f"shifted to {new_from}-{new_to} (retry {retry + 1}/{MAX_PAGE_RETRIES})")
            values["page_from"], values["page_to"] = new_from, new_to


def _fill_party(page, act, values):
    log("Filling Party tab...")
    open_tab(page, "nav-profile-tab", "nav-profile")
    if _row_count(page, PARTY_ROWS):
        raise RuntimeError("Party table already has rows; refusing to add duplicates")

    for number, party in enumerate(values["parties"], 1):
        choose_option(
            page, "#party_type", party["party_type"], "Party Type",
            aliases={"executant": "Executant", "claimant": "Claimant"},
        )
        party_type_shown = _selected_text(page, "#party_type")
        if not party_type_shown:
            raise RuntimeError(f"Party {number}: Party Type shows empty after selecting {party['party_type']!r}")
        fill_field(page, "#party_name", party["name"], "Party Name")
        fill_field(page, "#party_relation_name", party["relation_name"], "Relation Name")
        act.check(f"Party {number} fields")

        prev_count = _row_count(page, PARTY_ROWS)
        page.locator("#createbtn").click()
        wait_row(page, PARTY_ROWS, [party["name"]], expected_count=prev_count + 1, timeout_ms=10_000)
        act.check(f"Add Party {number}", expect_saved=False)
        count = _row_count(page, PARTY_ROWS)
        if count != number or count <= prev_count:
            raise RuntimeError(f"After adding party {number} the table has {count} row(s)")
        log(f"Party {number}/{len(values['parties'])} verified in DOM: {party_type_shown} {party['name']}")

    log("Saving Party tab (waiting for HTTP 200 OK)...")
    click_save(page, act, "Party Save", pane_sel="#nav-profile", expect_saved_alert=False)


def _village_name_sim(option_text, village):
    text = re.sub(r"\s*\([^()]*\)\s*$", "", str(option_text))
    option_names = [Forms.norm(part) for part in text.split("/") if Forms.norm(part)]
    village_names = [Forms.norm(part) for part in str(village).split("/") if Forms.norm(part)]
    return max(
        (
            difflib.SequenceMatcher(None, option_name, village_name).ratio()
            for option_name in option_names
            for village_name in village_names
        ),
        default=0,
    )


def _try_village(page, thana_no, villages, what="Property Village/Thana", listv2_already_fetched=False):
    """Type the Thana No in Village/Thana and click a matching option. Returns the chosen text or None."""
    inp = page.locator("#prop_village")
    items = page.locator("#prop_village_suggestions li")
    suffix = re.compile(rf"\(\s*0*{re.escape(thana_no)}(?:\s*/[^()]*)?\s*\)\s*$")
    search_names = list(dict.fromkeys([str(v).strip() for v in villages if str(v).strip()]))
    attempts = [(thana_no, "thana")]
    if len(thana_no) > 1:
        attempts.append((thana_no[:-1], "thana"))
    for name in search_names:
        attempts.append((name, "name"))
        attempts.extend((name[:length], "name") for length in range(len(name) - 1, 1, -1))
    attempts.append(("", "fallback"))
    attempts = list(dict.fromkeys(attempts))

    for attempt_idx, (text, search_mode) in enumerate(attempts):
        inp.scroll_into_view_if_needed()
        inp.click()
        inp.fill("")
        if text:
            def _trigger_village_search(_t=text):
                inp.press_sequentially(_t, delay=30)
                inp.dispatch_event("input")
                inp.dispatch_event("keyup")

            if hasattr(page, "expect_response") and (not listv2_already_fetched or attempt_idx > 0):
                try:
                    with page.expect_response(
                        lambda r: (
                            getattr(getattr(r, "request", None), "method", "") == "POST"
                            and "user/v2/village/listv2" in str(getattr(r, "url", "") or "")
                        ),
                        timeout=4_000,
                    ) as resp_info:
                        _trigger_village_search()
                    resp = resp_info.value
                    status = getattr(resp, "status", 200)
                    if isinstance(status, int) and status != 200:
                        raise RuntimeError(f"{what}: village/listv2 returned HTTP {status} (expected 200)")
                    log(f"{what}: village/listv2 -> HTTP {status if isinstance(status, int) else 200}")
                except PWTimeout:
                    pass
            else:
                _trigger_village_search()
        else:
            inp.press("ArrowDown")
        _wait_short_condition(page, lambda: _suggestions_ready(items), timeout_ms=700, step_ms=40)
        if not _suggestions_ready(items):
            log(f"{what}: no options after searching {text!r}")
            continue
        page.locator("#prop_village_suggestions").evaluate("e => e.style.display = 'block'")
        texts = [t.strip() for t in items.all_inner_texts()]
        log(f"{what}: typed {text!r}, options: {texts[:10]}")

        def score(i):
            return max(_village_name_sim(texts[i], v) for v in villages)

        hits = [i for i, t in enumerate(texts) if suffix.search(t)]
        if hits:
            idx = max(hits, key=score)
            if len(hits) > 1:
                log(f"{what}: {len(hits)} options match Thana No {thana_no}; took the closest to {villages}")
        else:
            exact = [
                i for i, t in enumerate(texts)
                if max(_village_name_sim(t, v) for v in villages) >= 0.99
            ]
            if exact:
                idx = max(exact, key=score)
            elif search_mode == "name":
                idx = max(range(len(texts)), key=score)
                if score(idx) < max(VILLAGE_FUZZY_MIN, 0.82):
                    log(f"{what}: name search {text!r} returned no close village match")
                    continue
                log(f"WARNING: {what}: no exact Thana suffix; name search matched {texts[idx]!r} to {villages}")
            else:
                log(f"{what}: options did not match Thana No {thana_no} or village name; trying fallback")
                continue
        items.nth(idx).click(force=True)
        _wait_short_condition(page, lambda: bool(_nonempty_str(inp.input_value())), timeout_ms=400, step_ms=35)
        shown = _nonempty_str(inp.input_value())
        if not shown:
            raise RuntimeError(f"{what}: field shows empty after selecting {texts[idx]!r}")
        log(f"{what}: selected {texts[idx]!r} (field shows {shown!r})")
        return texts[idx]
    return None


def _pick_circle_and_village(page, prop, act=None):
    """Try each candidate circle until one gives a village. Raises if none does."""
    for number, cand in enumerate(prop["candidates"], 1):
        log(f"Property: trying circle {number}/{len(prop['candidates'])}: {cand['circle']!r} for Thana No {prop['thana_no']}")
        writes_before = len(act.writes) if act is not None else 0
        pick_village_progressive_backspace(
            page,
            value=clean_name(cand["circle"]),
            input_sel="#prop_circle",
            list_sel="#prop_circle_suggestions",
            hidden_sel="#prop_circle_id",
            what="Property Circle",
            require_id=False,
        )
        circle_shown = _nonempty_str(page.locator("#prop_circle").input_value())
        has_circle_hidden = bool(page.locator("#prop_circle_id").count())
        circle_id = (
            _nonempty_str(page.locator("#prop_circle_id").evaluate("e => e.value"))
            if has_circle_hidden
            else ""
        )
        if not circle_shown:
            raise RuntimeError(f"Property Circle: #prop_circle shows empty after selecting {cand['circle']!r}")
        if has_circle_hidden and not circle_id:
            raise RuntimeError(f"Property Circle: hidden #prop_circle_id is empty for {circle_shown!r}")
        log(f"Property Circle verified: text={circle_shown!r}, hidden_id={circle_id!r}")
        listv2_seen = False
        if act is not None:
            for _m, url, status in act.writes[writes_before:]:
                if "user/v2/village/listv2" in str(url):
                    if isinstance(status, int) and status != 200:
                        raise RuntimeError(f"Property Circle: village/listv2 failed with HTTP {status} (expected 200)")
                    listv2_seen = True
        villages = list(dict.fromkeys([
            *cand["villages"],
            *(prop.get("search_names") or []),
        ]))
        if _try_village(page, prop["thana_no"], [v for v in villages if v], listv2_already_fetched=listv2_seen):
            return
        log(f"Property: no village for Thana No {prop['thana_no']} under circle {cand['circle']!r}")
    raise RuntimeError(
        f"No circle gave a village for Thana No {prop['thana_no']}; tried {[c['circle'] for c in prop['candidates']]}"
    )


def _comma_values(value, label="value"):
    numbers = [number.strip() for number in str("" if value is None else value).split(",")]
    if not numbers or any(not number for number in numbers):
        raise ValueError(f"Invalid comma-separated {label}: {value!r}")
    return numbers


def _normalize_comma_list(value, label="value"):
    return ",".join(_comma_values(value, label=label))


def _group_properties(properties):
    """Combine Khasra numbers when Thana and Khata are the same."""
    grouped = []
    by_key = {}

    for prop in properties:
        raw_khata = str(prop["khata_no"]).strip()
        khata_no = _normalize_comma_list(raw_khata, label="Khata No.") if "," in raw_khata else raw_khata
        thana_no = str(prop["thana_no"]).strip()
        key = (thana_no, khata_no)
        values = _comma_values(prop["khasra_no"], label="Khasra No.")

        if key not in by_key:
            row = dict(prop)
            row["khata_no"] = khata_no
            row["khasra_no"] = []
            by_key[key] = row
            grouped.append(row)

        merged = by_key[key]["khasra_no"]
        for khasra_no in values:
            if khasra_no not in merged:
                merged.append(khasra_no)

    for prop in grouped:
        prop["khasra_no"] = ",".join(prop["khasra_no"])

    return grouped


def _fill_multi_number_field(page, selector, value, what):
    """Fill #khata_no or #khasra_no, trying compact and spaced comma variants."""
    loc = page.locator(selector)
    compact = value.replace(" ", "")
    variants = [
        compact,
        value,
        value.replace(",", ", "),
    ]

    for variant in dict.fromkeys(variants):
        loc.fill(variant)
        got = loc.input_value()
        if got:
            loc.press("Tab")
            page.wait_for_timeout(40)
            got = loc.input_value()
            if got and got.replace(" ", "") == compact:
                log(f"{what}: {got}")
                return got

        loc.fill("")
        loc.press_sequentially(variant, delay=25)
        got = loc.input_value()
        if got:
            loc.press("Tab")
            page.wait_for_timeout(40)
            got = loc.input_value()
            if got and got.replace(" ", "") == compact:
                log(f"{what}: {got}")
                return got

    got = loc.input_value()
    raise RuntimeError(
        f"{what}: wanted {value!r} but the field shows {got!r} "
        "after compact/spaced and sequential entry retries"
    )


def _fill_khasra_field(page, value):
    return _fill_multi_number_field(page, "#khasra_no", value, "Khasra No.")


def _fill_khata_field(page, value):
    return _fill_multi_number_field(page, "#khata_no", value, "Khata No.")


def _fill_property(page, act, values):
    log("Filling Property tab...")
    open_tab(page, "nav-property-tab", "nav-property")
    if _row_count(page, PROPERTY_ROWS):
        raise RuntimeError("Property table already has rows; refusing to add duplicates")

    district = clean_name(page.locator("#volume_edit_district").inner_text())
    sro = clean_name(page.locator("#volume_edit_sro").inner_text())
    if not district or not sro:
        raise RuntimeError("Volume Details did not show a District and Registration Office")
    log(f"Volume Details -> District: {district!r}, Registration Office: {sro!r}")

    properties = _group_properties(values["properties"])
    total_rows = len(properties)
    row_number = 0
    for prop in properties:
        row_number += 1
        khata_no = prop["khata_no"]
        khasra_no = prop["khasra_no"]
        fill_property_input(page, "#prop_district", "#prop_district_suggestions", "#prop_district_id", district, "Property District")
        page.locator("#prop_sro").wait_for(state="visible", timeout=5_000)
        fill_property_input(page, "#prop_sro", "#prop_sro_suggestions", "#prop_sro_id", sro, "Property Registration Office")
        page.locator("#prop_circle").wait_for(state="visible", timeout=5_000)
        _pick_circle_and_village(page, prop, act=act)
        khata_entered = _fill_khata_field(page, khata_no)
        khasra_entered = _fill_khasra_field(page, khasra_no)
        act.check(f"Property {row_number} fields")

        prev_count = _row_count(page, PROPERTY_ROWS)
        page.locator("#createpropbtn").click()
        wait_row(
            page,
            PROPERTY_ROWS,
            [khata_entered, khasra_entered],
            expected_count=prev_count + 1,
            timeout_ms=10_000,
        )
        act.check(f"Add Property {row_number}", expect_saved=False)
        count = _row_count(page, PROPERTY_ROWS)
        if count != row_number or count <= prev_count:
            raise RuntimeError(f"After adding property {row_number} the table has {count} row(s)")
        log(
            f"Property {row_number}/{total_rows} verified in DOM: "
            f"Khata {khata_entered}, Khasra {khasra_entered}"
        )

    log("Saving Property tab (waiting for HTTP 200 OK)...")
    click_save(page, act, "Property Save", pane_sel="#nav-property", expect_saved_alert=False)


def fill_all(page, values, clear_existing=False, on_pages_conflict=None):
    """Fill and save every tab. Returns the review notes (empty when everything matched exactly).

    clear_existing=True deletes saved Party and Property rows first (In-Progress deeds).
    on_pages_conflict(page_from, page_to) -> (new_from, new_to) handles pages the portal rejects.
    """
    values = dict(values)
    Forms.REVIEW_NOTES.clear()
    Forms.REVIEW_NOTES.extend(values.get("lookup_notes", []))
    _check_modify_radio_is_no(page)
    if clear_existing:
        clear_saved(page)
    act = Activity(page)
    act.start()
    try:
        _fill_index(page, act, values, on_pages_conflict)
        _fill_party(page, act, values)
        _fill_property(page, act, values)
    finally:
        act.stop()
    return list(Forms.REVIEW_NOTES)


def submit_deed(page):
    """Click Submit, require POST .../meta-data/v1/request/create 200 OK plus a 'created successfully' alert,
    then require the portal to return to Search Index. Never retry a SubmitUnconfirmed blindly."""
    button = page.locator("#addVolumeBtn")
    button.wait_for(state="visible")
    act = Activity(page)
    act.start()
    try:
        if hasattr(page, "expect_response"):
            def _create_matcher(r):
                req = getattr(r, "request", None)
                method = getattr(req, "method", "")
                url = str(getattr(r, "url", "") or "")
                return method in ("POST", "PUT") and "meta-data/v1/request/create" in url

            try:
                with page.expect_response(_create_matcher, timeout=20_000) as resp_info:
                    button.click()
                resp = resp_info.value
                status = getattr(resp, "status", None)
                if isinstance(status, int) and status >= 400:
                    _wait_short_condition(
                        page,
                        lambda: any(Forms.BAD_ALERT.search(m) for m in act.dialogs),
                        timeout_ms=800,
                        step_ms=40,
                    )
            except PWTimeout:
                pass
        else:
            button.click()
            if not act.wait_for_event(timeout_ms=20_000):
                raise SubmitUnconfirmed("Submit was clicked but no server request or alert followed")

        waited = 0
        while waited < 15_000:
            created = any(CREATED_ALERT.search(m) for m in act.dialogs)
            wrote = any(
                m in ("POST", "PUT") and "meta-data/v1/request/create" in str(u) and s == 200
                for m, u, s in act.writes
            )
            errors = [w for w in act.writes if isinstance(w[2], int) and w[2] != 200]
            bad = [
                m for m in act.dialogs
                if Forms.BAD_ALERT.search(m) and not CONFIRM_ALERT.search(m) and not CREATED_ALERT.search(m)
            ]
            if (created and wrote) or errors or bad:
                break
            page.wait_for_timeout(50)
            waited += 50

        for method, url, status in act.writes:
            log(f"Submit: {method} {url} -> {status}")
        for msg in act.dialogs:
            log(f"Submit: portal alert: {msg}")

        errors = [w for w in act.writes if isinstance(w[2], int) and w[2] != 200]
        bad = [
            m for m in act.dialogs
            if Forms.BAD_ALERT.search(m) and not CONFIRM_ALERT.search(m) and not CREATED_ALERT.search(m)
        ]
        created = any(CREATED_ALERT.search(m) for m in act.dialogs)
        wrote = any(
            m in ("POST", "PUT") and "meta-data/v1/request/create" in str(u) and s == 200
            for m, u, s in act.writes
        )
        if errors or bad:
            raise SubmitUnconfirmed(f"Submit failed. Server errors: {errors}. Alerts: {bad}")
        if not (created and wrote):
            raise SubmitUnconfirmed(f"Submit unconfirmed (created alert: {created}, successful write: {wrote})")
    finally:
        act.stop()

    try:
        page.locator("#deed_status").wait_for(state="visible", timeout=20_000)
        button.wait_for(state="hidden", timeout=10_000)
    except PWTimeout:
        raise SubmitUnconfirmed("Submit was accepted but the Search Index page did not reappear")
    log("Submit confirmed: created successfully and back on Search Index")