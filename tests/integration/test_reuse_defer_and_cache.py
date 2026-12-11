import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from automation_engine import batch_extract, batch_runner, deed, extract, runner  # noqa: E402
from automation_engine.excel import thana, worklist  # noqa: E402
from automation_engine.pdf import data_processor as processor  # noqa: E402
from automation_engine.state import State  # noqa: E402
from tests.unit.test_d2_excel import make_thana_xlsx, make_worklist_xlsx  # noqa: E402


def _make_1page_pdf(path: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Sample Deed PDF")
    doc.save(str(path))
    doc.close()


class _FakeLocator:
    def __init__(self, visible=False):
        self._visible = visible

    def click(self, timeout=None):
        return None

    def wait_for(self, state=None, timeout=None):
        return None

    def is_visible(self):
        return self._visible

    def count(self):
        return 0

    @property
    def first(self):
        return self


class _FakePage:
    url = "https://portal/digitize/metaDataCreation"

    def __init__(self):
        self.form_visible = False

    def on(self, *_args):
        return None

    def locator(self, selector, **_kw):
        if selector == "#deed_status":
            return _FakeLocator(visible=True)
        if selector == "#addVolumeBtn":
            return _FakeLocator(visible=self.form_visible)
        return _FakeLocator(visible=False)

    def wait_for_timeout(self, _ms):
        return None


class ReusePdfAndDeferExtractionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "data"
        self.home.mkdir()
        (self.home / "logs").mkdir()
        (self.home / "returned_data").mkdir()
        (self.home / "downloads").mkdir()
        make_worklist_xlsx(self.home / "worklist.xlsx", [[1, "Purnea Sadar", 1990, 5, 1, 5, "NEW"]])
        make_thana_xlsx(self.home / "THANA_NO.xlsx", [["Purnea Sadar", "Krityanand Nagar", "341", "Banaili"]])

    def tearDown(self):
        self._tmp.cleanup()

    def _seed_deed_pdf(self, sig: str, deed_no: str, year: str = "1990", vol_id: str = "5", status: str = "P") -> tuple[Path, Path]:
        folder = self.home / "downloads" / f"deed_{deed_no}_{year}_vol{vol_id}"
        folder.mkdir(parents=True, exist_ok=True)
        pdf = folder / f"{vol_id}_{deed_no}_{year}.pdf"
        _make_1page_pdf(pdf)
        (folder / "meta.json").write_text(
            json.dumps(
                {
                    "volume_id": vol_id,
                    "doct_no": deed_no,
                    "presentation_year": year,
                    "list_row": ["1", "Purnea Sadar", year, vol_id, "1"],
                    "list_status": status,
                    "pdf_saved": True,
                }
            ),
            encoding="utf-8",
        )
        return folder, pdf

    def test_download_next_skips_download_and_orders_extraction_failed_last(self):
        out_dir = self.home / "downloads"
        sig = "purnea sadar|1990|5|1"
        folder_101, _ = self._seed_deed_pdf(sig, "101")
        folder_102, _ = self._seed_deed_pdf(sig, "102")

        prior = State(out_dir / "state.json", report_path=self.home / "returned_data" / "processing_report.csv")
        prior.mark(sig, "101", "extraction_failed", "previous failure")
        # Reload in a new run so state._attempted starts empty
        state = State(out_dir / "state.json", report_path=self.home / "returned_data" / "processing_report.csv")

        page = _FakePage()
        with mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(deed, "reload_list", return_value=deed.ListResult(True, ["101", "102"])), \
             mock.patch.object(deed, "_download_selected", side_effect=AssertionError("must not download")):
            first = deed.download_next(page, ["1", "Purnea Sadar", "1990", "5", "1"], state, sig, "P")
            self.assertEqual(first.kind, "deed")
            self.assertEqual(first.deed, "102")
            self.assertEqual(first.folder, folder_102)
            self.assertTrue(first.reused_pdf)

            second = deed.download_next(page, ["1", "Purnea Sadar", "1990", "5", "1"], state, sig, "P")
            self.assertEqual(second.kind, "deed")
            self.assertEqual(second.deed, "101")
            self.assertEqual(second.folder, folder_101)
            self.assertTrue(second.reused_pdf)

    def test_standard_runner_reuses_pdf_marks_extraction_failed_and_retries_last(self):
        out_dir = self.home / "downloads"
        sig = "purnea sadar|1990|5|1"
        self._seed_deed_pdf(sig, "101")
        self._seed_deed_pdf(sig, "102")

        state = State(out_dir / "state.json", report_path=self.home / "returned_data" / "processing_report.csv")
        counters = runner.Counters()
        record = {
            "registration_office": "Purnea Sadar",
            "volume_year": "1990",
            "volume_no": "5",
            "book_no": "1",
        }
        page = _FakePage()

        events: list[tuple[str, str]] = []
        attempts_101 = [0]

        def fake_ensure_extracted(folder: Path):
            deed_no = folder.name.split("_")[1]
            events.append(("extract", deed_no))
            if deed_no == "101" and attempts_101[0] == 0:
                attempts_101[0] += 1
                raise extract.ExtractionError("temporary extraction error")
            extracted = {
                "Presentation Date": "10-01-1990",
                "Registration Date": "12-01-1990",
                "Page No. From": "",
                "Page No. To": "",
                "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                "Properties": [["Banaili", "341", "22", "45"]],
            }
            out = folder / f"5_{deed_no}_1990_extracted.json"
            out.write_text(json.dumps(extracted), encoding="utf-8")
            return out

        def fake_open_form(_page, deed_no: str):
            events.append(("open_form", deed_no))

        def fake_fill(_page, _values, clear_existing=False, on_pages_conflict=None):
            events.append(("fill", "ok"))
            return []

        def fake_reload_list(_page, st):
            if st == "P":
                pending = [d for d in ("101", "102") if not state.tried(sig, d)]
                return deed.ListResult(True, pending or [])
            return deed.ListResult(True, [])

        with mock.patch.dict(os.environ, {"AUTOMATION_HOME": str(self.home)}), \
             mock.patch.object(thana, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(runner, "OUT_DIR", out_dir), \
             mock.patch.object(runner, "LIST_ORDER", ("P",)), \
             mock.patch.object(runner, "MAX_DEEDS", 0), \
             mock.patch.object(runner, "AUTO_SUBMIT", True), \
             mock.patch.object(deed, "reload_list", side_effect=fake_reload_list), \
             mock.patch.object(runner, "reload_list", side_effect=fake_reload_list), \
             mock.patch.object(deed, "_download_selected", side_effect=AssertionError("must not download PDF")), \
             mock.patch.object(runner, "find_worklist_row", return_value=(object(), ["1", "Purnea Sadar", "1990", "5", "1"])), \
             mock.patch.object(runner, "process_volume", return_value=deed.Outcome("ready")), \
             mock.patch.object(runner, "ensure_extracted", side_effect=fake_ensure_extracted), \
             mock.patch.object(runner, "open_deed_form", side_effect=fake_open_form), \
             mock.patch.object(runner, "fill_all", side_effect=fake_fill), \
             mock.patch.object(runner, "submit_deed", return_value=None):
            thana.load()
            runner.run_volume(page, state, record, sig, counters)

        # 101 failed extraction first -> deferred; 102 extracted & filled; then 101 retried last!
        self.assertEqual(
            events,
            [
                ("extract", "101"),
                ("extract", "102"),
                ("open_form", "102"),
                ("fill", "ok"),
                ("extract", "101"),
                ("open_form", "101"),
                ("fill", "ok"),
            ],
        )
        self.assertEqual(state.data["deeds"][f"{sig}#101"]["status"], "submitted")
        self.assertEqual(state.data["deeds"][f"{sig}#102"]["status"], "submitted")

    def test_batch_runner_reuses_pdf_marks_extraction_failed_and_retries_last(self):
        out_dir = self.home / "downloads"
        sig = "purnea sadar|1990|5|1"
        self._seed_deed_pdf(sig, "101")
        self._seed_deed_pdf(sig, "102")

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        batch_calls: list[list[str]] = []
        filled_deeds: list[str] = []

        def fake_run_batch(pdfs, **kwargs):
            self.assertTrue(kwargs.get("explicit_cache"))
            names = [Path(p).name for p in pdfs]
            batch_calls.append(names)
            succeeded = []
            failed = []
            for p in pdfs:
                p = Path(p)
                if "101" in p.name and len(batch_calls) == 1:
                    failed.append((p.resolve(), "simulated timeout"))
                    continue
                extracted = {
                    "Presentation Date": "10-01-1990",
                    "Registration Date": "12-01-1990",
                    "Page No. From": "",
                    "Page No. To": "",
                    "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                    "Properties": [["Banaili", "", "22", "45"]],
                }
                (p.parent / f"{p.stem}_extracted.json").write_text(json.dumps(extracted), encoding="utf-8")
                succeeded.append(p.resolve())
            return batch_extract.BatchExtractionSummary(
                submitted_pdfs=[Path(p).resolve() for p in pdfs],
                succeeded_pdfs=succeeded,
                failed_pdfs=failed,
            )

        def fake_open_form(_page, item):
            filled_deeds.append(item.deed)

        def fake_fill_all(_page, values, clear_existing=False, on_pages_conflict=None):
            return []

        from automation_engine.excel import thana as thana_mod

        page = _FakePage()
        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "1990",
                "LIST_ORDER": "P",
                "AUTO_SUBMIT": "true",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana_mod, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, page)), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1990", "5", "1"]), \
             mock.patch.object(batch_runner, "dl_ensure_search_index", return_value=["1", "Purnea Sadar", "1990", "5", "1"]), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(deed, "reload_list", return_value=deed.ListResult(True, ["101", "102"])), \
             mock.patch.object(deed, "_download_selected", side_effect=AssertionError("must not download PDF")), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", side_effect=fake_open_form), \
             mock.patch.object(batch_runner, "fill_all", side_effect=fake_fill_all), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res = batch_runner.run_batch(target_deeds=2)

        self.assertEqual(res["filled"], 2)
        self.assertEqual(batch_calls, [["5_101_1990.pdf", "5_102_1990.pdf"], ["5_101_1990.pdf"]])
        # 102 is filled first, 101 retried and filled at last
        self.assertEqual(filled_deeds, ["102", "101"])
        state = State(out_dir / "state.json", report_path=self.home / "returned_data" / "processing_report.csv")
        self.assertEqual(state.data["deeds"][f"{sig}#102"]["status"], "submitted")
        self.assertEqual(state.data["deeds"][f"{sig}#101"]["status"], "submitted")


class MandatoryExplicitCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pdf = self.root / "5_101_1990.pdf"
        _make_1page_pdf(self.pdf)
        self.crops_dir = self.root / "crops"
        self.out_dir = self.root / "output"

    def tearDown(self):
        self._tmp.cleanup()

    def test_data_processor_enforces_explicit_prompt_cache_even_with_env_false(self):
        created_caches = []
        used_configs = []

        class _Caches:
            def list(self):
                return []

            def create(self, model=None, config=None):
                created_caches.append((model, getattr(config, "display_name", "")))
                return SimpleNamespace(name="cachedContents/mandatory-local-1")

        class _Models:
            def count_tokens(self, model=None, contents=None):
                return SimpleNamespace(total_tokens=2048)

            def generate_content(self, model=None, contents=None, config=None):
                used_configs.append(getattr(config, "cached_content", None))
                return SimpleNamespace(
                    text=json.dumps(
                        {
                            "Presentation Date": "10-01-1990",
                            "Registration Date": "12-01-1990",
                            "Page No. From": "1",
                            "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                            "Properties": [["Banaili", "341", "22", "45"]],
                        }
                    ),
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=3000,
                        cached_content_token_count=2000,
                        candidates_token_count=120,
                        thoughts_token_count=20,
                        total_token_count=3140,
                    ),
                )

        fake_client = SimpleNamespace(caches=_Caches(), models=_Models())
        crop_dir = self.crops_dir / self.pdf.stem
        crop_dir.mkdir(parents=True)

        with mock.patch.dict(os.environ, {"CACHE_PROMPT": "false", "GEMINI_API_KEY": "test-key"}), \
             mock.patch.object(processor.genai, "Client", return_value=fake_client), \
             mock.patch.object(processor, "OUTPUT_DIR", self.out_dir), \
             mock.patch.object(processor, "CROPS_DIR", self.crops_dir), \
             mock.patch.object(processor, "load_prompt", return_value="System prompt"), \
             mock.patch.object(processor, "prepare_crops", return_value=(crop_dir, 1)), \
             mock.patch.object(processor, "build_contents", return_value=(["IMG1"], 1)):
            processor.main(["--input", str(self.pdf), "--model", "gemini-3.8-flash"])

        self.assertEqual(len(created_caches), 1)
        self.assertEqual(used_configs, ["cachedContents/mandatory-local-1"])

        with self.assertRaises(SystemExit):
            processor.main(["--input", str(self.pdf), "--no-cache"])

    def test_data_processor_fails_if_explicit_cache_creation_fails(self):
        class _Caches:
            def list(self):
                return []

            def create(self, **_kw):
                raise RuntimeError("cache quota failure")

        fake_client = SimpleNamespace(
            caches=_Caches(),
            models=SimpleNamespace(count_tokens=lambda **_kw: SimpleNamespace(total_tokens=2048)),
        )
        with mock.patch.object(processor, "validate_prompt_token_floor", return_value=2048):
            with self.assertRaisesRegex(RuntimeError, "mandatory"):
                processor.get_or_create_cache(fake_client, "gemini-3.8-flash", "prompt text")

    def test_batch_extract_cli_uses_explicit_cache_by_default_and_blocks_disabling(self):
        with mock.patch.object(batch_extract, "list_pdfs", return_value=[self.pdf]), \
             mock.patch.object(batch_extract, "run_batch_extraction") as run_mock:
            run_mock.return_value = batch_extract.BatchExtractionSummary(
                submitted_pdfs=[self.pdf], succeeded_pdfs=[self.pdf]
            )
            batch_extract.main(["--input", str(self.pdf)])
        self.assertTrue(run_mock.call_args.kwargs["explicit_cache"])

        with self.assertRaises(ValueError):
            batch_extract.run_batch_extraction(pdfs=[self.pdf], explicit_cache=False)

        with self.assertRaises(SystemExit):
            batch_extract.main(["--input", str(self.pdf), "--no-explicit-cache"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
