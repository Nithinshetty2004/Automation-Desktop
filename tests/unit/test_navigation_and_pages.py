import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from automation_engine import batch_runner, deed, fill, runner  # noqa: E402
from automation_engine.returned import load_extracted, save_page_range  # noqa: E402
from automation_engine.state import PORTAL_MAX_PAGE_LIMIT, State  # noqa: E402


def _make_pdf_pages(path: Path, count: int) -> None:
    import pymupdf

    doc = pymupdf.open()
    for i in range(count):
        p = doc.new_page()
        p.insert_text((72, 72), f"Page {i + 1}")
    doc.save(str(path))
    doc.close()


class _FakeLoc:
    def __init__(self, visible: bool = False, wait_exc: Exception | None = None):
        self._visible = visible
        self._wait_exc = wait_exc
        self.clicks = 0

    def is_visible(self):
        return self._visible

    def wait_for(self, state=None, timeout=None):
        if self._wait_exc is not None:
            raise self._wait_exc
        if state == "visible" and not self._visible:
            raise TimeoutError("not visible")
        if state == "hidden" and self._visible:
            raise TimeoutError("still visible")

    def click(self, timeout=None):
        self.clicks += 1

    def count(self):
        return 1 if self._visible else 0

    @property
    def first(self):
        return self


class NativeBackNavigationTests(unittest.TestCase):
    def test_stage1_uses_go_back_and_skips_back_after_final_target_deed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "downloads"
            ret_dir = Path(tmp) / "returned_data"
            state = State(out_dir / "state.json", report_path=ret_dir / "processing_report.csv")
            tracker = batch_runner._BatchDownloadTracker(state, processed_path=ret_dir / "batch_done.json")

            record = {
                "registration_office": "Purnea Sadar",
                "volume_year": "1990",
                "volume_no": "5",
                "book_no": "1",
            }
            sig = "purnea sadar|1990|5|1"
            go_back_calls = []

            class _Page:
                url = "https://portal/digitize/metaDataCreation"

                def __init__(self):
                    self.form_open = False
                    self.backbtn = _FakeLoc(visible=False)

                def go_back(self, wait_until=None):
                    go_back_calls.append(wait_until)
                    self.form_open = False

                def locator(self, selector, **_kw):
                    if selector in ("#deed_status", "#deed_no"):
                        return _FakeLoc(visible=not self.form_open)
                    if selector == "#addVolumeBtn":
                        return _FakeLoc(visible=self.form_open)
                    if "back" in selector.lower():
                        return self.backbtn
                    return _FakeLoc(visible=False)

            page = _Page()
            seq = ["101", "102"]
            idx = [0]

            def fake_dl(_page, _cells, _tracker, _sig, _status):
                d = seq[idx[0]]
                idx[0] += 1
                page.form_open = True  # Simulated deed page left open after PDF download
                folder = out_dir / f"deed_{d}_1990_vol5"
                folder.mkdir(parents=True, exist_ok=True)
                _make_pdf_pages(folder / f"5_{d}_1990.pdf", 1)
                return deed.Outcome("deed", deed=d, folder=folder, reused_pdf=False)

            items = []
            with mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1990", "5", "1"]) as open_vol, \
                 mock.patch.object(batch_runner, "return_to_list", side_effect=AssertionError("must not reopen volume list")), \
                 mock.patch.object(batch_runner, "dl_ensure_search_index", side_effect=AssertionError("must not use portal back")), \
                 mock.patch.object(batch_runner, "download_next", side_effect=fake_dl):
                batch_runner._stage1_download_volume(
                    page, tracker, record, sig, ("P",), target_deeds=2, downloaded_items=items
                )

            self.assertEqual([it.deed for it in items], ["101", "102"])
            # Called after deed 101, NOT called after final target deed 102!
            self.assertEqual(go_back_calls, ["domcontentloaded"])
            self.assertEqual(page.backbtn.clicks, 0)
            self.assertEqual(open_vol.call_count, 1)

    def test_failed_deed_recovery_uses_go_back_and_falls_back_only_on_failure(self):
        record = {"registration_office": "Purnea Sadar", "volume_year": "1990", "volume_no": "5", "book_no": "1"}

        # 1) Batch failed deed recovery succeeds via go_back without reopening list
        go_back_calls = []

        class _GoodBackPage:
            url = "https://portal/digitize/metaDataCreation"

            def __init__(self):
                self.form_open = True

            def go_back(self, wait_until=None):
                go_back_calls.append(wait_until)
                self.form_open = False

            def locator(self, selector, **_kw):
                if selector in ("#deed_status", "#deed_no"):
                    return _FakeLoc(visible=not self.form_open)
                if selector == "#addVolumeBtn":
                    return _FakeLoc(visible=self.form_open)
                return _FakeLoc(visible=False)

        good_page = _GoodBackPage()
        with mock.patch.object(batch_runner, "return_to_list") as ret_mock, \
             mock.patch.object(batch_runner, "dl_open_volume") as reopen_mock:
            batch_runner._ensure_search_index_after_fill(good_page, record, 5000, failed=True)
        self.assertEqual(go_back_calls, ["domcontentloaded"])
        ret_mock.assert_not_called()
        reopen_mock.assert_not_called()

        # 2) If go_back genuinely fails to land on Search Index, falls back to reopening volume
        class _BadBackPage:
            url = "https://portal/digitize/metaDataCreation"

            def go_back(self, wait_until=None):
                raise RuntimeError("navigation failed")

            def locator(self, selector, **_kw):
                return _FakeLoc(visible=(selector == "#addVolumeBtn"))

        with mock.patch.object(batch_runner, "return_to_list") as ret_mock, \
             mock.patch.object(batch_runner, "dl_open_volume") as reopen_mock:
            batch_runner._ensure_search_index_after_fill(_BadBackPage(), record, 5000, failed=True)
        ret_mock.assert_called_once()
        reopen_mock.assert_called_once()

        # 3) Standard runner failed deed recovery also uses native go_back
        runner_page = _GoodBackPage()
        go_back_calls.clear()
        with mock.patch.object(runner, "_reopen") as r_reopen:
            runner._ensure_search_index(runner_page, record, ["c"], failed=True)
        self.assertEqual(go_back_calls, ["domcontentloaded"])
        r_reopen.assert_not_called()

    def test_go_back_to_search_index_4step_fallback_chain(self):
        record = {"registration_office": "Purnea Sadar", "volume_year": "1990", "volume_no": "5", "book_no": "1"}

        class _ChainPage:
            url = "https://portal/digitize/metaDataCreation"

            def __init__(self, mode: str):
                self.mode = mode  # 'already' | 'native_back' | 'portal_back' | 'reopen'
                self.form_open = mode != "already"
                self.go_back_calls = 0
                self.portal_back_clicks = 0

            def go_back(self, wait_until=None):
                self.go_back_calls += 1
                if self.mode == "native_back":
                    self.form_open = False
                elif self.mode == "reopen":
                    raise RuntimeError("browser history unavailable")

            def locator(self, selector, **_kw):
                if selector in ("#deed_status", "#deed_no"):
                    return _FakeLoc(visible=not self.form_open)
                if selector == "#addVolumeBtn":
                    return _FakeLoc(visible=self.form_open)
                if selector == "#backbtn:visible":
                    if self.mode == "portal_back":
                        parent = self

                        class _PortalBack(_FakeLoc):
                            def click(self, timeout=None):
                                parent.portal_back_clicks += 1
                                parent.form_open = False

                        return _PortalBack(visible=True)
                    return _FakeLoc(visible=False)
                return _FakeLoc(visible=False)

            def wait_for_timeout(self, _ms):
                return None

        # Step 1: already on Search Index -> no back calls, no reopen
        p1 = _ChainPage("already")
        with mock.patch.object(batch_runner, "return_to_list") as ret_m, \
             mock.patch.object(batch_runner, "dl_open_volume") as open_m:
            batch_runner._go_back_to_search_index(p1, record, search_index_timeout_ms=600)
        self.assertEqual(p1.go_back_calls, 0)
        ret_m.assert_not_called()
        open_m.assert_not_called()

        # Step 2: Chrome native Back succeeds
        p2 = _ChainPage("native_back")
        with mock.patch.object(batch_runner, "return_to_list") as ret_m, \
             mock.patch.object(batch_runner, "dl_open_volume") as open_m:
            batch_runner._go_back_to_search_index(p2, record, search_index_timeout_ms=600)
        self.assertEqual(p2.go_back_calls, 1)
        self.assertEqual(p2.portal_back_clicks, 0)
        ret_m.assert_not_called()
        open_m.assert_not_called()

        # Step 3: Chrome native Back stays on form -> falls back to portal Back button
        p3 = _ChainPage("portal_back")
        with mock.patch.object(batch_runner, "return_to_list") as ret_m, \
             mock.patch.object(batch_runner, "dl_open_volume") as open_m:
            batch_runner._go_back_to_search_index(p3, record, search_index_timeout_ms=600)
        self.assertEqual(p3.go_back_calls, 1)
        self.assertEqual(p3.portal_back_clicks, 1)
        ret_m.assert_not_called()
        open_m.assert_not_called()

        # Step 4: both Back steps fail -> last-resort reopen volume
        p4 = _ChainPage("reopen")
        with mock.patch.object(batch_runner, "return_to_list") as ret_m, \
             mock.patch.object(batch_runner, "dl_open_volume") as open_m:
            batch_runner._go_back_to_search_index(p4, record, search_index_timeout_ms=600)
        ret_m.assert_called_once()
        open_m.assert_called_once()


class SequentialAndRandomPageNumberTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "data"
        (self.home / "downloads").mkdir(parents=True)
        (self.home / "returned_data").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self, deed_no: str, pages: int, gemini_from: str = "") -> tuple[Path, dict]:
        folder = self.home / "downloads" / f"deed_{deed_no}_1990_vol5"
        folder.mkdir(parents=True, exist_ok=True)
        _make_pdf_pages(folder / f"5_{deed_no}_1990.pdf", pages)
        meta = {
            "volume_id": "5",
            "doct_no": deed_no,
            "presentation_year": "1990",
            "list_row": ["1", "Purnea Sadar", "1990", "5", "1"],
        }
        (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (folder / f"5_{deed_no}_1990_extracted.json").write_text(
            json.dumps(
                {
                    "Presentation Date": "10-01-1990",
                    "Registration Date": "12-01-1990",
                    "Page No. From": gemini_from,
                    "Page No. To": "999" if gemini_from else "",
                    "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                    "Properties": [["Banaili", "341", "22", "45"]],
                }
            ),
            encoding="utf-8",
        )
        return folder, meta

    def test_ignores_gemini_page_numbers_and_assigns_sequentially_by_pdf_count(self):
        state = State(self.home / "downloads" / "state.json", report_path=self.home / "returned_data" / "processing_report.csv")
        sig = "purnea sadar|1990|5|1"

        # Seed deeds with distracting Gemini-extracted page numbers (should be completely ignored)
        f1, m1 = self._seed("10", pages=3, gemini_from="450")
        f2, m2 = self._seed("20", pages=2, gemini_from="12")
        f3, m3 = self._seed("5", pages=4, gemini_from="88")  # Out-of-order / In-Progress deed!

        v1, _ = runner._resolve_pages(state, sig, "10", f1, m1, {"page_from_hint": "450"})
        save_page_range(f1, m1, v1["page_from"], v1["page_to"])

        # Simulate skipping a failed deed (say 15 never resolved) -> Deed 20 gets 4-5, then Deed 5 gets 6-9
        v2, _ = batch_runner._resolve_pages(state, sig, "20", f2, m2, {"page_from_hint": "12"})
        save_page_range(f2, m2, v2["page_from"], v2["page_to"])

        v3, _ = runner._resolve_pages(state, sig, "5", f3, m3, {"page_from_hint": "88"})
        save_page_range(f3, m3, v3["page_from"], v3["page_to"])

        self.assertEqual((v1["page_from"], v1["page_to"]), ("1", "3"))
        self.assertEqual((v2["page_from"], v2["page_to"]), ("4", "5"))
        self.assertEqual((v3["page_from"], v3["page_to"]), ("6", "9"))

    def test_portal_rejection_triggers_random_valid_range_retries_and_preserves_seq(self):
        state = State(self.home / "downloads" / "state.json", report_path=self.home / "returned_data" / "processing_report.csv")
        sig = "purnea sadar|1990|5|1"

        f1, m1 = self._seed("101", pages=3, gemini_from="777")
        v1, _ = batch_runner._resolve_pages(state, sig, "101", f1, m1, {"page_from_hint": "777"})
        save_page_range(f1, m1, v1["page_from"], v1["page_to"])
        self.assertEqual((v1["page_from"], v1["page_to"]), ("1", "3"))

        tried_ranges = []

        def on_conflict(tried_from, tried_to):
            tried_ranges.append((int(tried_from), int(tried_to)))
            new_from, new_to = state.shift_pages(sig, "101", tried_from, tried_to, 3)
            save_page_range(f1, m1, new_from, new_to)
            return str(new_from), str(new_to)

        click_save = mock.Mock(
            side_effect=[
                RuntimeError("Index Save failed. Alerts: ['The start and end pages have already been assigned to another document in this volume']"),
                RuntimeError("Index Save failed. Alerts: ['The start and end pages have already been assigned to another document in this volume']"),
                None,
            ]
        )

        with mock.patch("automation_engine.fill.open_tab"), \
             mock.patch("automation_engine.fill.fill_date"), \
             mock.patch("automation_engine.fill._select_instrument"), \
             mock.patch("automation_engine.fill.fill_field"), \
             mock.patch("automation_engine.fill.click_save", click_save), \
             mock.patch("automation_engine.fill.log"):
            values = {
                "presentation_date": "10-01-1990",
                "registration_date": "12-01-1990",
                "page_from": v1["page_from"],
                "page_to": v1["page_to"],
            }
            fill._fill_index(object(), mock.Mock(), values, on_pages_conflict=on_conflict)

        # Initial 1-3 rejected + 1st random range rejected -> 2nd random range accepted!
        self.assertEqual(len(tried_ranges), 2)
        final_start, final_end = int(values["page_from"]), int(values["page_to"])
        self.assertGreaterEqual(final_start, 1)
        self.assertLessEqual(final_end, PORTAL_MAX_PAGE_LIMIT)
        self.assertEqual(final_end - final_start + 1, 3)
        self.assertNotIn((final_start, final_end), tried_ranges)

        # Saved back into extracted JSON
        disk = json.loads((f1 / "5_101_1990_extracted.json").read_text(encoding="utf-8"))
        self.assertEqual((disk["Page No. From"], disk["Page No. To"]), (str(final_start), str(final_end)))

        # Subsequent Deed 102 (2 pages) continues sequentially past rejected 1-3 without jumping to random range!
        f2, m2 = self._seed("102", pages=2)
        v2, _ = batch_runner._resolve_pages(state, sig, "102", f2, m2, {})
        self.assertEqual(int(v2["page_to"]) - int(v2["page_from"]) + 1, 2)
        if not (4 <= final_end and final_start <= 5):
            self.assertEqual((v2["page_from"], v2["page_to"]), ("4", "5"))

    def test_normal_runner_falls_back_to_next_year_on_miss_and_stops_when_all_missed(self):
        import os
        from types import SimpleNamespace
        from automation_engine.session import StopRun

        records = [
            {"registration_office": "Purnea Sadar", "volume_year": "1990", "volume_no": "5", "book_no": "1"},
            {"registration_office": "Purnea Sadar", "volume_year": "1985", "volume_no": "5", "book_no": "1"},
        ]
        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        attempted = []

        def fake_run_vol(_page, state, rec, sig, counters):
            attempted.append(rec["volume_year"])
            if rec["volume_year"] == "1990":
                raise runner.VolumeRetry("no matching row in the portal list", not_found=True)
            counters.deeds += 1

        page = mock.MagicMock()
        with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(self.home), "DEED_NO": ""}), \
             mock.patch.object(runner, "OUT_DIR", self.home / "downloads"), \
             mock.patch.object(runner, "ONLY_VOLUMES", ["5"]), \
             mock.patch.object(runner, "MAX_VOLUMES", 1), \
             mock.patch.object(runner, "MAX_DEEDS", 0), \
             mock.patch.object(runner, "NOT_FOUND_ATTEMPTS", 1), \
             mock.patch.object(runner, "prepare_worklist", return_value=records), \
             mock.patch.object(runner, "thana"), \
             mock.patch.object(runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(runner, "launch_or_attach", return_value=(None, page)), \
             mock.patch.object(runner, "login", return_value=True), \
             mock.patch.object(runner, "_recover_for_retry"), \
             mock.patch.object(runner, "run_volume", side_effect=fake_run_vol):
            runner.run()

        self.assertEqual(attempted, ["1990", "1985"])

        # Clear state and test all-missed stops with explicit StopRun
        (self.home / "downloads" / "state.json").unlink(missing_ok=True)
        attempted_miss = []

        def fake_all_miss(_page, state, rec, sig, counters):
            attempted_miss.append(rec["volume_year"])
            raise runner.VolumeRetry("no matching row in the portal list", not_found=True)

        with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(self.home), "DEED_NO": ""}), \
             mock.patch.object(runner, "OUT_DIR", self.home / "downloads"), \
             mock.patch.object(runner, "ONLY_VOLUMES", ["5"]), \
             mock.patch.object(runner, "MAX_VOLUMES", 1), \
             mock.patch.object(runner, "MAX_DEEDS", 0), \
             mock.patch.object(runner, "NOT_FOUND_ATTEMPTS", 1), \
             mock.patch.object(runner, "prepare_worklist", return_value=records), \
             mock.patch.object(runner, "thana"), \
             mock.patch.object(runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(runner, "launch_or_attach", return_value=(None, page)), \
             mock.patch.object(runner, "login", return_value=True), \
             mock.patch.object(runner, "_recover_for_retry"), \
             mock.patch.object(runner, "run_volume", side_effect=fake_all_miss):
            with self.assertRaisesRegex(StopRun, "None of the loaded worklist volumes were found on the portal"):
                runner.run()

        self.assertEqual(attempted_miss, ["1990", "1985"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
