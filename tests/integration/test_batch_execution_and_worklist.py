import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core.controller import Controller, RunState, Snapshot  # noqa: E402
from app.core.env_service import EnvService, FieldType  # noqa: E402
from app.core.paths import Paths  # noqa: E402
from app.ui.pages.automation_page import AutomationPage  # noqa: E402
from automation_engine import batch_extract, batch_runner  # noqa: E402
from automation_engine.deed import Outcome  # noqa: E402
from automation_engine.excel import worklist  # noqa: E402
from automation_engine.pdf import data_processor as processor  # noqa: E402
from tests.unit.test_d2_excel import make_thana_xlsx, make_worklist_xlsx  # noqa: E402


def _make_1page_pdf(path: Path) -> None:
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=200, height=200)
    page.insert_text((20, 40), "Deed test PDF")
    doc.save(str(path))
    doc.close()


class WorklistSortingAndOnlyYearTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.xlsx = make_worklist_xlsx(
            self.root / "worklist.xlsx",
            [
                [1, "Purnea Sadar", 1988, 10, 1, 5, "NEW"],
                [2, "Purnea Sadar", 1990, 2, 1, 5, "NEW"],
                [3, "Purnea Sadar", 1990, 10, 1, 5, "NEW"],
                [4, "Purnea Sadar", 1990, 1, 1, 5, "NEW"],
                [5, "Purnea Sadar", 1989, 2, 1, 5, "NEW"],
                [6, "Purnea Sadar", 1985, 2, 1, 5, "NEW"],
            ],
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_sort_order_is_year_descending_then_volume_ascending(self):
        records = worklist.load_worklist(self.xlsx)
        pairs = [(r["volume_year"], r["volume_no"]) for r in records]
        self.assertEqual(
            pairs,
            [
                ("1990", "1"),
                ("1990", "2"),
                ("1990", "10"),
                ("1989", "2"),
                ("1988", "10"),
                ("1985", "2"),
            ],
        )

    def test_only_volumes_and_only_year_filtering_rules(self):
        records = worklist.load_worklist(self.xlsx)

        # 1. Volume set + ONLY_YEAR set -> strict match on both volume and year
        both = worklist.filter_worklist_records(records, only_volumes=["2"], only_years=["1989"])
        self.assertEqual([(r["volume_year"], r["volume_no"]) for r in both], [("1989", "2")])

        # 2. Volume set + ONLY_YEAR unset -> ALL matching years sorted Year DESC, then Volume ASC
        all_years = worklist.filter_worklist_records(records, only_volumes=["2", "10"], only_years=[])
        self.assertEqual(
            [(r["volume_year"], r["volume_no"]) for r in all_years],
            [("1990", "2"), ("1990", "10"), ("1989", "2"), ("1988", "10"), ("1985", "2")],
        )

        # 3. Volume unset + ONLY_YEAR set -> Year DESC, Volume ASC filtered to ONLY_YEAR
        year_only = worklist.filter_worklist_records(records, only_volumes=[], only_years=["1990"])
        self.assertEqual(
            [(r["volume_year"], r["volume_no"]) for r in year_only],
            [("1990", "1"), ("1990", "2"), ("1990", "10")],
        )

    def test_env_service_validates_only_year(self):
        env_path = self.root / ".env"
        example_path = ROOT / "config" / ".env.example"
        env_path.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
        svc = EnvService(env_path, example_path, self.root / "backups")
        schema = svc.schema()
        self.assertIn("ONLY_YEAR", schema)
        self.assertEqual(schema["ONLY_YEAR"].field_type, FieldType.LIST)

        self.assertEqual(svc.validate_all({"ONLY_YEAR": "1990, 1989"}), {})
        errs = svc.validate_all({"ONLY_YEAR": "1990,bad"})
        self.assertIn("ONLY_YEAR", errs)


class GeminiBatchExtractionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.dl = self.root / "downloads" / "deed_101_1989_vol5"
        self.dl.mkdir(parents=True)
        self.pdf = self.dl / "5_101_1989.pdf"
        _make_1page_pdf(self.pdf)
        self.out_dir = self.root / "output"
        self.crops_dir = self.root / "crops"

    def tearDown(self):
        self._tmp.cleanup()

    def test_explicit_cache_batch_extraction_writes_json_usage_csv_and_cleans_cache(self):
        extracted_payload = json.dumps([
            "10-01-1989",
            "15-01-1989",
            "1",
            [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
            [["Banaili", "341", "12", "45"]],
        ])

        class FakeClient:
            def __init__(outer):
                outer.deleted_caches = []
                outer.uploaded_jsonl = ""

                class Caches:
                    def create(_, model, config):
                        return SimpleNamespace(name="cachedContents/test-123", expire_time="2026-12-12T00:00:00Z")

                    def delete(_, name):
                        outer.deleted_caches.append(name)

                class Models:
                    def count_tokens(_, model, contents):
                        return SimpleNamespace(total_tokens=2048)

                class Files:
                    def upload(_, file, config):
                        outer.uploaded_jsonl = Path(file).read_text(encoding="utf-8")
                        return SimpleNamespace(name="files/batch-in-1")

                    def download(_, file):
                        rec = {
                            "key": "0",
                            "response": {
                                "candidates": [
                                    {
                                        "finishReason": "STOP",
                                        "content": {"parts": [{"text": extracted_payload}]},
                                    }
                                ],
                                "usageMetadata": {
                                    "promptTokenCount": 5000,
                                    "cachedContentTokenCount": 4000,
                                    "candidatesTokenCount": 200,
                                    "thoughtsTokenCount": 100,
                                    "totalTokenCount": 5300,
                                    "serviceTier": "BATCH",
                                },
                            },
                        }
                        return (json.dumps(rec) + "\n").encode("utf-8")

                class Batches:
                    def __init__(b_self):
                        b_self.polls = 0

                    def create(b_self, model, src, config):
                        return SimpleNamespace(name="batches/job-1")

                    def get(b_self, name):
                        b_self.polls += 1
                        state_name = "JOB_STATE_RUNNING" if b_self.polls == 1 else "JOB_STATE_SUCCEEDED"
                        return SimpleNamespace(
                            state=SimpleNamespace(name=state_name),
                            dest=SimpleNamespace(file_name="files/batch-out-1"),
                        )

                outer.caches = Caches()
                outer.models = Models()
                outer.files = Files()
                outer.batches = Batches()

        fake_client = FakeClient()
        crop_dir = self.crops_dir / self.pdf.stem
        crop_dir.mkdir(parents=True)
        (crop_dir / "first_page_marked.png").write_bytes(b"png")

        with mock.patch.object(processor, "OUTPUT_DIR", self.out_dir), \
             mock.patch.object(processor, "CROPS_DIR", self.crops_dir), \
             mock.patch.object(processor, "load_prompt", return_value="System prompt text"), \
             mock.patch.object(processor, "prepare_crops", return_value=(crop_dir, 1)), \
             mock.patch.object(processor, "build_contents", return_value=(["IMAGE 1"], 1)):
            summary = batch_extract.run_batch_extraction(
                pdfs=[self.pdf],
                model="gemini-3.1-pro-preview",
                explicit_cache=True,
                poll_seconds=1,
                client=fake_client,
            )

        self.assertEqual(summary.succeeded_pdfs, [self.pdf.resolve()])
        self.assertEqual(summary.failed_pdfs, [])
        self.assertEqual(fake_client.deleted_caches, ["cachedContents/test-123"])
        self.assertIn('"cachedContent": "cachedContents/test-123"', fake_client.uploaded_jsonl)

        deed_json = json.loads((self.dl / "5_101_1989_extracted.json").read_text(encoding="utf-8"))
        self.assertEqual(deed_json["Page No. From"], "1")
        self.assertEqual(deed_json["Page No. To"], "1")
        self.assertTrue((self.out_dir / "gemini-3.1-pro-preview_usage_batch.csv").is_file())


class BatchPipelineAndUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "data"
        self.home.mkdir()
        (self.home / "logs").mkdir()
        (self.home / "backups").mkdir()
        (self.home / ".env").write_text(
            "SYSTEM_ID=SYS-01\nONLY_VOLUMES=5\nONLY_YEAR=1990\nMAX_DEEDS=10\nAUTO_SUBMIT=true\n",
            encoding="utf-8",
        )
        make_worklist_xlsx(
            self.home / "worklist.xlsx",
            [
                [1, "Purnea Sadar", 1990, 5, 1, 5, "NEW"],
                [2, "Purnea Sadar", 1985, 5, 1, 5, "NEW"],
            ],
        )
        make_thana_xlsx(
            self.home / "THANA_NO.xlsx",
            [["Purnea Sadar", "Krityanand Nagar", "341", "Banaili"]],
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_stage1_stage2_stage3_pipeline_order_enrichment_and_filling(self):
        out_dir = self.home / "downloads"
        out_dir.mkdir()
        events = []

        class _Locator:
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

            def on(self, *_args):
                return None

            def locator(self, selector, **_kw):
                if selector in ("#deed_status", "#deed_no"):
                    return _Locator(visible=True)
                return _Locator(visible=False)

            def go_back(self, wait_until=None):
                return None

            def wait_for_timeout(self, _ms):
                return None

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        dl_sequence = ["101", "102", "103"]
        dl_idx = [0]

        def fake_download_next(page, cells, tracker, sig, status):
            if status != "P" or dl_idx[0] >= len(dl_sequence):
                return Outcome("empty")
            deed = dl_sequence[dl_idx[0]]
            dl_idx[0] += 1
            folder = out_dir / f"deed_{deed}_1990_vol5"
            folder.mkdir(parents=True, exist_ok=True)
            pdf = folder / f"5_{deed}_1990.pdf"
            _make_1page_pdf(pdf)
            (folder / "meta.json").write_text(
                json.dumps(
                    {
                        "volume_id": "5",
                        "doct_no": deed,
                        "presentation_year": "1990",
                        "list_row": ["1", "Purnea Sadar", "1990", "5", "1"],
                        "list_status": "P",
                    }
                ),
                encoding="utf-8",
            )
            events.append(("stage1_download", deed))
            return Outcome("deed", deed=deed, folder=folder)

        def fake_run_batch(pdfs, **_kw):
            events.append(("stage2_batch", [p.name for p in pdfs]))
            for p in pdfs:
                stem = p.stem
                extracted = {
                    "Presentation Date": "10-01-1990",
                    "Registration Date": "12-01-1990",
                    "Page No. From": "",
                    "Page No. To": "",
                    "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                    "Properties": [["Banaili", "", "22", "45"]],
                }
                (p.parent / f"{stem}_extracted.json").write_text(json.dumps(extracted), encoding="utf-8")
            return batch_extract.BatchExtractionSummary(submitted_pdfs=list(pdfs), succeeded_pdfs=list(pdfs))

        filled_values = []

        def fake_fill_all(page, values, clear_existing=False, on_pages_conflict=None):
            events.append(("stage3_fill", values["properties"][0]["thana_no"], values["page_from"]))
            filled_values.append(values)
            return []

        from automation_engine.excel import thana as thana_mod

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
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _FakePage())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1990", "5", "1"]), \
             mock.patch.object(batch_runner, "dl_ensure_search_index", return_value=["1", "Purnea Sadar", "1990", "5", "1"]), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(batch_runner, "download_next", side_effect=fake_download_next), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", return_value=None), \
             mock.patch.object(batch_runner, "fill_all", side_effect=fake_fill_all), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res = batch_runner.run_batch(target_deeds=2)

        self.assertEqual(res, {"downloaded": 2, "extracted": 2, "filled": 2, "failed": 0})
        # Order must be Stage 1 (all PDFs) -> Stage 2 (Batch) -> Stage 3 (Enrich & Fill)
        self.assertEqual(events[0], ("stage1_download", "101"))
        self.assertEqual(events[1], ("stage1_download", "102"))
        self.assertEqual(events[2], ("stage2_batch", ["5_101_1990.pdf", "5_102_1990.pdf"]))
        self.assertEqual(events[3], ("stage3_fill", "341", "1"))
        self.assertEqual(events[4], ("stage3_fill", "341", "2"))

        # Check enriched & page-assigned JSON persisted into deed folders before filling
        j1 = json.loads((out_dir / "deed_101_1990_vol5" / "5_101_1990_extracted.json").read_text(encoding="utf-8"))
        j2 = json.loads((out_dir / "deed_102_1990_vol5" / "5_102_1990_extracted.json").read_text(encoding="utf-8"))
        self.assertEqual(j1["Properties"][0][1], "341")
        self.assertEqual((j1["Page No. From"], j1["Page No. To"]), ("1", "1"))
        self.assertEqual((j2["Page No. From"], j2["Page No. To"]), ("2", "2"))

    def test_processed_batch_deeds_do_not_repeat_across_runs(self):
        out_dir = self.home / "downloads"
        out_dir.mkdir()
        portal_deeds = ["101", "102", "103", "104", "105", "106"]

        class _Locator:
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

            def on(self, *_args):
                return None

            def locator(self, selector, **_kw):
                return _Locator(visible=(selector in ("#deed_status", "#deed_no")))

            def go_back(self, wait_until=None):
                return None

            def wait_for_timeout(self, _ms):
                return None

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        def fake_download_next(page, cells, tracker, sig, status):
            if status != "P":
                return Outcome("empty")
            deed = next((d for d in portal_deeds if not tracker.tried(sig, d)), None)
            if deed is None:
                return Outcome("all_tried", labels=portal_deeds)
            folder = out_dir / f"deed_{deed}_1990_vol5"
            folder.mkdir(parents=True, exist_ok=True)
            pdf = folder / f"5_{deed}_1990.pdf"
            _make_1page_pdf(pdf)
            (folder / "meta.json").write_text(
                json.dumps(
                    {
                        "volume_id": "5",
                        "doct_no": deed,
                        "presentation_year": "1990",
                        "list_row": ["1", "Purnea Sadar", "1990", "5", "1"],
                        "list_status": "P",
                    }
                ),
                encoding="utf-8",
            )
            return Outcome("deed", deed=deed, folder=folder)

        def fake_run_batch(pdfs, **_kw):
            for p in pdfs:
                extracted = {
                    "Presentation Date": "10-01-1990",
                    "Registration Date": "12-01-1990",
                    "Page No. From": "",
                    "Page No. To": "",
                    "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                    "Properties": [["Banaili", "", "22", "45"]],
                }
                (p.parent / f"{p.stem}_extracted.json").write_text(json.dumps(extracted), encoding="utf-8")
            return batch_extract.BatchExtractionSummary(submitted_pdfs=list(pdfs), succeeded_pdfs=list(pdfs))

        run1_filled = []
        run2_filled = []
        active_sink = [run1_filled]

        def fake_fill_all(page, values, clear_existing=False, on_pages_conflict=None):
            active_sink[0].append(values["properties"][0]["thana_no"])
            return []

        from automation_engine.excel import thana as thana_mod

        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "1990",
                "LIST_ORDER": "P",
                "AUTO_SUBMIT": "false",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana_mod, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _FakePage())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1990", "5", "1"]), \
             mock.patch.object(batch_runner, "dl_ensure_search_index", return_value=["1", "Purnea Sadar", "1990", "5", "1"]), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(batch_runner, "download_next", side_effect=fake_download_next), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", return_value=None), \
             mock.patch.object(batch_runner, "fill_all", side_effect=fake_fill_all), \
             mock.patch.object(batch_runner.control, "manual_confirm", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res1 = batch_runner.run_batch(target_deeds=3)
            self.assertEqual(res1["filled"], 3)
            self.assertTrue((out_dir / "deed_101_1990_vol5").is_dir())
            self.assertTrue((out_dir / "deed_103_1990_vol5").is_dir())
            self.assertFalse((out_dir / "deed_104_1990_vol5").exists())

            # Second run with same volume & year and Number of Deeds=3 must NOT repeat 101-103
            active_sink[0] = run2_filled
            res2 = batch_runner.run_batch(target_deeds=3)
            self.assertEqual(res2["filled"], 3)
            self.assertTrue((out_dir / "deed_104_1990_vol5").is_dir())
            self.assertTrue((out_dir / "deed_106_1990_vol5").is_dir())

        done_file = self.home / "returned_data" / "batch_done.json"
        self.assertTrue(done_file.is_file())
        done_keys = json.loads(done_file.read_text(encoding="utf-8"))
        self.assertEqual(len(done_keys), 6)

    def test_automation_page_has_dedicated_batch_controls_and_graceful_stop_only_while_filling(self):
        fake_ctl = mock.MagicMock()
        fake_ctl.paths = Paths(self.home)
        fake_ctl.snapshot.return_value = Snapshot(state=RunState.STOPPED, system_id="SYS-01")
        env_svc = EnvService(self.home / ".env", ROOT / "config" / ".env.example", self.home / "backups")

        page = AutomationPage(fake_ctl, on_change=lambda: None, env_service=env_svc)
        try:
            page.refresh(fake_ctl.snapshot())

            # Standard sync Start keeps calling ctl.start()
            page.btn_start.click()
            fake_ctl.start.assert_called_once()
            fake_ctl.start_batch.assert_not_called()

            # Dedicated Start Batch button calls ctl.start_batch() with Number of Deeds
            fake_ctl.reset_mock()
            page.batch_deeds_input.setText("4")
            page.btn_batch_start.click()
            fake_ctl.start_batch.assert_called_once_with(target_deeds=4)
            fake_ctl.start.assert_not_called()

            # Empty Number of Deeds passes None (all configured deeds/volumes)
            fake_ctl.reset_mock()
            page.batch_deeds_input.clear()
            page.btn_batch_start.click()
            fake_ctl.start_batch.assert_called_once_with(target_deeds=None)

            # Invalid non-numeric input is rejected cleanly
            fake_ctl.reset_mock()
            page.batch_deeds_input.setText("abc")
            with mock.patch("app.ui.pages.automation_page.QMessageBox.warning") as warn:
                page.btn_batch_start.click()
                warn.assert_called_once()
            fake_ctl.start_batch.assert_not_called()

            # Stage 1 (Downloading): Graceful Stop disabled, Stop Batch enabled, Sync controls disabled
            page.refresh(
                Snapshot(
                    state=RunState.RUNNING,
                    system_id="SYS-01",
                    execution_kind="batch",
                    batch_stage="Batch Stage 1: Downloading PDFs",
                )
            )
            self.assertFalse(page.btn_batch_start.isEnabled())
            self.assertFalse(page.btn_batch_graceful_stop.isEnabled())
            self.assertTrue(page.btn_batch_stop.isEnabled())
            self.assertFalse(page.btn_start.isEnabled())
            self.assertFalse(page.btn_stop.isEnabled())
            self.assertFalse(page.btn_force.isEnabled())

            # Stage 2 (Gemini Batch): Graceful Stop still disabled, Stop Batch enabled
            page.refresh(
                Snapshot(
                    state=RunState.RUNNING,
                    system_id="SYS-01",
                    execution_kind="batch",
                    batch_stage="Batch Stage 2: Gemini Batch Extraction",
                )
            )
            self.assertFalse(page.btn_batch_graceful_stop.isEnabled())
            self.assertTrue(page.btn_batch_stop.isEnabled())

            # Stage 3 Filling: Graceful Stop becomes enabled!
            page.refresh(
                Snapshot(
                    state=RunState.RUNNING,
                    system_id="SYS-01",
                    execution_kind="batch",
                    batch_stage="Batch Stage 3: Filling Forms",
                )
            )
            self.assertTrue(page.btn_batch_graceful_stop.isEnabled())
            self.assertTrue(page.btn_batch_stop.isEnabled())
            page.btn_batch_graceful_stop.click()
            fake_ctl.stop.assert_called_once()
        finally:
            page.shutdown()
            page.close()
            self.app.processEvents()

    def test_overview_page_execution_type_defaults_to_batch_and_supports_synchronized(self):
        from app.ui.pages.overview_page import OverviewPage

        fake_ctl = mock.MagicMock()
        fake_ctl.paths = Paths(self.home)
        fake_ctl.snapshot.return_value = Snapshot(state=RunState.STOPPED, system_id="SYS-01")
        env_svc = EnvService(self.home / ".env", ROOT / "config" / ".env.example", self.home / "backups")

        page = OverviewPage(fake_ctl, on_change=lambda: None, env_service=env_svc)
        try:
            page.refresh(fake_ctl.snapshot())

            # Default is Batch mode
            self.assertEqual(page.selected_execution_type(), "batch")
            self.assertEqual(page.execution_type_combo.currentText(), "Batch mode")
            page.btn_start.click()
            fake_ctl.start_batch.assert_called_once_with(target_deeds=None)
            fake_ctl.start.assert_not_called()

            # Switching to Synchronized mode triggers normal sync start()
            fake_ctl.reset_mock()
            page.set_execution_type("sync")
            self.assertEqual(page.selected_execution_type(), "sync")
            page.btn_start.click()
            fake_ctl.start.assert_called_once_with()
            fake_ctl.start_batch.assert_not_called()

            # Selector disables while worker is running and disables Stop during Batch Stage 1
            page.refresh(
                Snapshot(
                    state=RunState.RUNNING,
                    system_id="SYS-01",
                    execution_kind="batch",
                    batch_stage="Batch Stage 1: Downloading PDFs",
                )
            )
            self.assertFalse(page.execution_type_combo.isEnabled())
            self.assertFalse(page.btn_stop.isEnabled())
        finally:
            page.close()
            self.app.processEvents()

    def test_batch_stage1_falls_back_to_next_year_on_portal_miss_and_stops_if_none_found(self):
        from automation_engine.navigation import VolumeNotFoundOnPortal
        from automation_engine.session import StopRun

        out_dir = self.home / "downloads"
        out_dir.mkdir()

        class _Loc:
            def __init__(self, visible=False):
                self._v = visible

            def click(self, timeout=None):
                return None

            def wait_for(self, state=None, timeout=None):
                return None

            def is_visible(self):
                return self._v

            def count(self):
                return 0

            @property
            def first(self):
                return self

        class _FakePage:
            url = "https://portal/digitize/metaDataCreation"

            def on(self, *_a):
                return None

            def locator(self, sel, **_kw):
                return _Loc(visible=(sel in ("#deed_status", "#deed_no")))

            def go_back(self, wait_until=None):
                return None

            def wait_for_timeout(self, _ms):
                return None

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        attempted_years = []

        def fake_open_volume(_page, rec):
            attempted_years.append(rec["volume_year"])
            if rec["volume_year"] == "1990":
                raise VolumeNotFoundOnPortal("no matching row in the portal list")
            return ["2", "Purnea Sadar", rec["volume_year"], "5", "1"]

        def fake_download_next(_page, cells, _tracker, _sig, status):
            if status != "P":
                return Outcome("empty")
            year = cells[2]
            folder = out_dir / f"deed_101_{year}_vol5"
            folder.mkdir(parents=True, exist_ok=True)
            _make_1page_pdf(folder / f"5_101_{year}.pdf")
            (folder / "meta.json").write_text(
                json.dumps({"volume_id": "5", "doct_no": "101", "presentation_year": year, "list_row": cells, "list_status": "P"}),
                encoding="utf-8",
            )
            return Outcome("deed", deed="101", folder=folder)

        def fake_run_batch(pdfs, **_kw):
            for p in pdfs:
                (p.parent / f"{p.stem}_extracted.json").write_text(
                    json.dumps(
                        {
                            "Presentation Date": "10-01-1985",
                            "Registration Date": "12-01-1985",
                            "Page No. From": "",
                            "Page No. To": "",
                            "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                            "Properties": [["Banaili", "", "22", "45"]],
                        }
                    ),
                    encoding="utf-8",
                )
            return batch_extract.BatchExtractionSummary(submitted_pdfs=list(pdfs), succeeded_pdfs=list(pdfs))

        from automation_engine.excel import thana as thana_mod

        # Case 1: 1990 not on portal, ONLY_YEAR unset, MAX_VOLUMES=1 -> skips 1990 and processes 1985!
        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "",
                "MAX_VOLUMES": "1",
                "LIST_ORDER": "P",
                "AUTO_SUBMIT": "true",
                "ON_VOLUME_FAILURE": "stop",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana_mod, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _FakePage())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", side_effect=fake_open_volume), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(batch_runner, "download_next", side_effect=fake_download_next), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", return_value=None), \
             mock.patch.object(batch_runner, "fill_all", return_value=[]), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res = batch_runner.run_batch(target_deeds=1)
        # Stage 1 checks 1990 (miss) -> 1985 (hit); Stage 3B stays on open 1985 without reopening
        self.assertEqual(attempted_years, ["1990", "1985"])
        self.assertEqual(res["filled"], 1)
        self.assertTrue((out_dir / "deed_101_1985_vol5").is_dir())

        # Case 2: ALL candidates missing on portal -> raises StopRun after checking both 1990 and 1985
        attempted_all_missed = []

        def fake_all_missed(_page, rec):
            attempted_all_missed.append(rec["volume_year"])
            raise VolumeNotFoundOnPortal("no matching row in the portal list")

        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "",
                "LIST_ORDER": "P",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana_mod, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _FakePage())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", side_effect=fake_all_missed):
            with self.assertRaisesRegex(StopRun, "None of the loaded worklist volumes were found on the portal"):
                batch_runner.run_batch(target_deeds=1)
        self.assertEqual(attempted_all_missed, ["1990", "1985"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
