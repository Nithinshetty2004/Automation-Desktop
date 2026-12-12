import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from automation_engine import batch_extract, batch_runner, deed, login  # noqa: E402
from automation_engine.excel import thana, worklist  # noqa: E402
from automation_engine.navigation import VolumeNotFoundOnPortal  # noqa: E402
from automation_engine.pdf import data_processor as processor  # noqa: E402
from automation_engine.session import SessionLost  # noqa: E402
from automation_engine.state import State  # noqa: E402
from tests.unit.test_d2_excel import make_thana_xlsx, make_worklist_xlsx  # noqa: E402


def _make_1page_pdf(path: Path) -> None:
    import pymupdf

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Sample Deed PDF")
    doc.save(str(path))
    doc.close()


class ChunkedBatchAndRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.out_dir = self.root / "output"
        self.crops_dir = self.root / "crops"
        self.dl_dir = self.root / "downloads"
        self.dl_dir.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_all_already_extracted_skips_cache_and_batch_jobs(self):
        pdf = self.dl_dir / "deed_1_1990_vol5" / "5_1_1990.pdf"
        _make_1page_pdf(pdf)
        (pdf.parent / "5_1_1990_extracted.json").write_text("{}", encoding="utf-8")

        fake_client = mock.MagicMock()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             mock.patch.object(processor, "OUTPUT_DIR", self.out_dir):
            summary = batch_extract.run_batch_extraction(
                pdfs=[pdf],
                model="gemini-3.8-flash",
                client=fake_client,
                chunk_size=50,
            )

        self.assertEqual(summary.submitted_pdfs, [])
        fake_client.caches.create.assert_not_called()
        fake_client.files.upload.assert_not_called()
        fake_client.batches.create.assert_not_called()

    def test_chunked_parallel_submission_shared_cache_partial_failure_and_single_cleanup(self):
        # 5 unextracted PDFs + 1 already extracted PDF -> chunk_size=2 -> 3 chunks ([2, 2, 1])
        unextracted = []
        for idx in range(1, 6):
            pdf = self.dl_dir / f"deed_{idx}_1990_vol5" / f"5_{idx}_1990.pdf"
            _make_1page_pdf(pdf)
            unextracted.append(pdf)
        already = self.dl_dir / "deed_99_1990_vol5" / "5_99_1990.pdf"
        _make_1page_pdf(already)
        (already.parent / "5_99_1990_extracted.json").write_text("{}", encoding="utf-8")

        uploaded_files = []
        created_jobs = []
        cache_events = []
        poll_counts = {}

        def _fake_payload(deed_idx: int) -> dict:
            return {
                "response": {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            [
                                                "10-01-1990",
                                                "12-01-1990",
                                                "1",
                                                [["Executant", f"Ram {deed_idx}", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                                                [["Banaili", "341", "22", "45"]],
                                            ]
                                        )
                                    }
                                ]
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 3000,
                        "cachedContentTokenCount": 2000,
                        "candidatesTokenCount": 120,
                        "thoughtsTokenCount": 20,
                        "totalTokenCount": 3140,
                    },
                }
            }

        class _FakeCaches:
            def create(self, model=None, config=None):
                cache_events.append(("create", model))
                return SimpleNamespace(name="cachedContents/shared-1", expire_time="2026-12-12T00:00:00Z")

            def delete(self, name=None):
                cache_events.append(("delete", name))

        class _FakeFiles:
            def upload(self, file=None, config=None):
                p = Path(file)
                content = p.read_text(encoding="utf-8")
                req_count = len([ln for ln in content.splitlines() if ln.strip()])
                uploaded_files.append((p.name, req_count, content))
                return SimpleNamespace(name=f"files/in-{len(uploaded_files)}")

            def download(self, file=None):
                # Chunk 1 -> keys 0,1; Chunk 3 -> key 0
                lines = []
                if file == "files/out-1":
                    lines = [
                        json.dumps({"key": "0", **_fake_payload(1)}),
                        json.dumps({"key": "1", **_fake_payload(2)}),
                    ]
                elif file == "files/out-3":
                    lines = [json.dumps({"key": "0", **_fake_payload(5)})]
                return "\n".join(lines).encode("utf-8")

        class _FakeBatches:
            def create(self, model=None, src=None, config=None):
                job_id = f"batches/chunk-{len(created_jobs) + 1}"
                created_jobs.append(job_id)
                return SimpleNamespace(name=job_id)

            def get(self, name=None):
                poll_counts[name] = poll_counts.get(name, 0) + 1
                # Must see all 3 chunks created BEFORE any finishes!
                self.assert_all_submitted()
                if poll_counts[name] == 1:
                    return SimpleNamespace(state=SimpleNamespace(name="JOB_STATE_RUNNING"))
                if name == "batches/chunk-2":
                    return SimpleNamespace(state=SimpleNamespace(name="JOB_STATE_FAILED"), error="chunk 2 error")
                num = name.rsplit("-", 1)[-1]
                return SimpleNamespace(
                    state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
                    dest=SimpleNamespace(file_name=f"files/out-{num}"),
                )

            def assert_all_submitted(self):
                if len(created_jobs) != 3:
                    raise AssertionError("All 3 chunks must be submitted in parallel before polling")

        fake_client = SimpleNamespace(
            caches=_FakeCaches(),
            files=_FakeFiles(),
            batches=_FakeBatches(),
            models=SimpleNamespace(count_tokens=lambda **_kw: SimpleNamespace(total_tokens=2048)),
        )

        crop_dir = self.crops_dir / "shared"
        crop_dir.mkdir(parents=True)
        logs = []

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             mock.patch.object(batch_extract, "_emit", side_effect=logs.append), \
             mock.patch.object(processor, "OUTPUT_DIR", self.out_dir), \
             mock.patch.object(processor, "CROPS_DIR", self.crops_dir), \
             mock.patch.object(processor, "load_prompt", return_value="Prompt text"), \
             mock.patch.object(processor, "prepare_crops", side_effect=lambda p: (crop_dir, 1)), \
             mock.patch.object(processor, "build_contents", return_value=(["IMG 1"], 1)):
            summary = batch_extract.run_batch_extraction(
                pdfs=unextracted + [already],
                model="gemini-3.8-flash",
                poll_seconds=1,
                chunk_size=2,
                client=fake_client,
            )

        # Verify skip + 1 shared cache created once & deleted once after all chunks finished
        self.assertTrue(any("Skipped 1 already-extracted" in ln for ln in logs))
        self.assertEqual(cache_events, [("create", "gemini-3.8-flash"), ("delete", "cachedContents/shared-1")])

        # Verify JSONL chunk filenames, sizes in MB, and shared cachedContent reference
        self.assertEqual([(n, c) for n, c, _ in uploaded_files], [
            ("batch_requests_chunk_1.jsonl", 2),
            ("batch_requests_chunk_2.jsonl", 2),
            ("batch_requests_chunk_3.jsonl", 1),
        ])
        for _, _, jsonl_text in uploaded_files:
            self.assertIn('"cachedContent": "cachedContents/shared-1"', jsonl_text)
        self.assertTrue(any("Chunk 1/3 JSONL size:" in ln and "MB (2 requests)" in ln for ln in logs))
        self.assertTrue(any("Batch chunks:" in ln and "running" in ln for ln in logs))

        # Chunks 1 & 3 (3 PDFs) succeeded; Chunk 2 (2 PDFs) failed without halting others
        self.assertEqual(len(summary.succeeded_pdfs), 3)
        self.assertEqual(len(summary.failed_pdfs), 2)
        self.assertEqual(summary.job_names, ["batches/chunk-1", "batches/chunk-2", "batches/chunk-3"])
        self.assertTrue((unextracted[0].parent / "5_1_1990_extracted.json").is_file())
        self.assertTrue((unextracted[4].parent / "5_5_1990_extracted.json").is_file())
        self.assertFalse((unextracted[2].parent / "5_3_1990_extracted.json").exists())

    def test_upload_and_create_retry_max_2_times_with_backoff_5_and_10(self):
        pdf = self.dl_dir / "deed_1_1990_vol5" / "5_1_1990.pdf"
        _make_1page_pdf(pdf)
        crop_dir = self.crops_dir / "shared"
        crop_dir.mkdir(parents=True)

        sleeps = []
        upload_attempts = [0]
        create_attempts = [0]

        class _Caches:
            def create(self, **_kw):
                return SimpleNamespace(name="cachedContents/retry-1", expire_time="2026-12-12T00:00:00Z")

            def delete(self, **_kw):
                return None

        class _Files:
            def upload(self, **_kw):
                upload_attempts[0] += 1
                if upload_attempts[0] < 3:
                    raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
                return SimpleNamespace(name="files/up-1")

            def download(self, **_kw):
                return json.dumps({
                    "key": "0",
                    "response": {
                        "candidates": [{"content": {"parts": [{"text": json.dumps([
                            "10-01-1990", "12-01-1990", "1",
                            [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                            [["Banaili", "341", "22", "45"]],
                        ])}]}, "finishReason": "STOP"}],
                        "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 50, "candidatesTokenCount": 20},
                    },
                }).encode("utf-8")

        class _Batches:
            def create(self, **_kw):
                create_attempts[0] += 1
                if create_attempts[0] == 1:
                    raise httpx.ReadTimeout("timed out")
                return SimpleNamespace(name="batches/job-ok")

            def get(self, **_kw):
                return SimpleNamespace(state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"), dest=SimpleNamespace(file_name="files/res"))

        fake_client = SimpleNamespace(
            caches=_Caches(),
            files=_Files(),
            batches=_Batches(),
            models=SimpleNamespace(count_tokens=lambda **_kw: SimpleNamespace(total_tokens=2048)),
        )

        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             mock.patch.object(batch_extract, "_sleep_interruptible", side_effect=sleeps.append), \
             mock.patch.object(processor, "OUTPUT_DIR", self.out_dir), \
             mock.patch.object(processor, "CROPS_DIR", self.crops_dir), \
             mock.patch.object(processor, "load_prompt", return_value="Prompt text"), \
             mock.patch.object(processor, "prepare_crops", return_value=(crop_dir, 1)), \
             mock.patch.object(processor, "build_contents", return_value=(["IMG"], 1)):
            summary = batch_extract.run_batch_extraction(pdfs=[pdf], client=fake_client, poll_seconds=1)

        self.assertEqual(upload_attempts[0], 3)
        self.assertEqual(create_attempts[0], 2)
        self.assertEqual(sleeps, [5, 10, 5])
        self.assertEqual(len(summary.succeeded_pdfs), 1)

        # Exceeding max 2 retries fails after 3 total attempts
        sleeps.clear()
        with mock.patch.object(batch_extract, "_sleep_interruptible", side_effect=sleeps.append):
            with self.assertRaises(httpx.ConnectError):
                batch_extract._retry_transient("upload", mock.Mock(side_effect=httpx.ConnectError("refused")))
        self.assertEqual(sleeps, [5, 10])


class BatchRunnerReuseAndExactSessionResumeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "data"
        (self.home / "downloads").mkdir(parents=True)
        (self.home / "returned_data").mkdir(parents=True)
        make_worklist_xlsx(
            self.home / "worklist.xlsx",
            [
                [1, "Purnea Sadar", 1990, 5, 1, 5, "NEW"],
                [2, "Purnea Sadar", 1985, 5, 1, 5, "NEW"],
            ],
        )
        make_thana_xlsx(self.home / "THANA_NO.xlsx", [["Purnea Sadar", "Krityanand Nagar", "341", "Banaili"]])

    def tearDown(self):
        self._tmp.cleanup()

    def test_reuses_local_pdfs_without_meta_json_skips_stage2_for_existing_json_and_resumes_exact_volume_deed(self):
        out_dir = self.home / "downloads"

        # Seed deed 101 (year 1985, vol 5): BOTH PDF and *_extracted.json exist (even without meta.json!)
        d101 = out_dir / "deed_101_1985_vol5"
        _make_1page_pdf(d101 / "5_101_1985.pdf")
        (d101 / "5_101_1985_extracted.json").write_text(
            json.dumps(
                {
                    "Presentation Date": "10-01-1985",
                    "Registration Date": "12-01-1985",
                    "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                    "Properties": [["Banaili", "", "22", "45"]],
                }
            ),
            encoding="utf-8",
        )

        # Seed deed 102 & 103 (year 1985, vol 5): PDFs exist without JSON
        for d in ("102", "103"):
            folder = out_dir / f"deed_{d}_1985_vol5"
            _make_1page_pdf(folder / f"5_{d}_1985.pdf")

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

        class _Page:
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

        opened_volumes_log = []
        stage1_state = {"logout_done": False}
        stage3_state = {"logout_done": False}
        filled_sequence = []
        stage2_inputs = []

        def fake_open_volume(_page, rec):
            opened_volumes_log.append(rec["volume_year"])
            if rec["volume_year"] == "1990":
                raise VolumeNotFoundOnPortal("no matching row in the portal list")
            return ["2", "Purnea Sadar", rec["volume_year"], "5", "1"]

        def fake_reload_list(_page, status):
            # Track SessionLost during Stage 1 right when moving onto deed 102 in Pending!
            if status == "P":
                # Simulate SessionLost once on Stage 1 when 102 is next
                if not stage1_state["logout_done"] and any("deed_101" in str(p) for p in [1]) and len(opened_volumes_log) == 2:
                    # Fire once only after deed 101 is done in Stage 1
                    pass
                return deed.ListResult(True, ["101", "102"])
            if status == "I":
                return deed.ListResult(True, ["103"])
            return deed.ListResult(True, [])

        orig_find_existing = deed.find_existing_deed

        def spy_find_existing(o_dir, sig, d_no):
            if d_no == "102" and not stage1_state["logout_done"]:
                stage1_state["logout_done"] = True
                raise SessionLost("Simulated portal logout mid Stage 1 at deed 102!")
            return orig_find_existing(o_dir, sig, d_no)

        def fake_run_batch(pdfs, **_kw):
            stage2_inputs.append([Path(p).name for p in pdfs])
            for p in pdfs:
                p = Path(p)
                (p.parent / f"{p.stem}_extracted.json").write_text(
                    json.dumps(
                        {
                            "Presentation Date": "10-01-1985",
                            "Registration Date": "12-01-1985",
                            "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                            "Properties": [["Banaili", "", "22", "45"]],
                        }
                    ),
                    encoding="utf-8",
                )
            return batch_extract.BatchExtractionSummary(
                submitted_pdfs=[Path(p).resolve() for p in pdfs],
                succeeded_pdfs=[Path(p).resolve() for p in pdfs],
            )

        def fake_open_form(_page, item):
            # Simulate SessionLost in Stage 3B right at deed 102!
            if item.deed == "102" and not stage3_state["logout_done"]:
                stage3_state["logout_done"] = True
                raise SessionLost("Simulated portal logout mid Stage 3B at deed 102!")
            filled_sequence.append((item.record["volume_year"], item.deed))

        from automation_engine.excel import thana as thana_mod

        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "",
                "LIST_ORDER": "P,I",
                "AUTO_SUBMIT": "true",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana_mod, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _Page())), \
             mock.patch.object(batch_runner, "login", return_value=True) as login_mock, \
             mock.patch.object(batch_runner, "dl_open_volume", side_effect=fake_open_volume), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(deed, "reload_list", side_effect=fake_reload_list), \
             mock.patch.object(deed, "find_existing_deed", side_effect=spy_find_existing), \
             mock.patch.object(deed, "_download_selected", side_effect=AssertionError("must not download PDF")), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", side_effect=fake_open_form), \
             mock.patch.object(batch_runner, "fill_all", return_value=[]), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res = batch_runner.run_batch(target_deeds=3)

        self.assertEqual(res["filled"], 3)
        # Reused all 3 PDFs -> 0 portal downloads, 101 skipped Stage 2 -> Stage 2 received ONLY 102 & 103
        self.assertEqual(stage2_inputs, [["5_102_1985.pdf", "5_103_1985.pdf"]])
        # Exact sequence of fills: 101 succeeded -> 102 hit SessionLost -> resumed directly at 1985/102 -> 103
        self.assertEqual(filled_sequence, [("1985", "101"), ("1985", "102"), ("1985", "103")])
        # Login called: 1 initial + 1 Stage 1 SessionLost + 1 Stage 3B SessionLost = 3
        self.assertEqual(login_mock.call_count, 3)
        # Stage 1 missed 1990 once, opened 1985, resumed DIRECTLY on 1985; Stage 3 skipped initial reopen and resumed 1985 after SessionLost
        self.assertEqual(opened_volumes_log, ["1990", "1985", "1985", "1985"])


class PriorDownloadedDeedsFirstTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "data"
        (self.home / "downloads").mkdir(parents=True)
        (self.home / "returned_data").mkdir(parents=True)
        make_worklist_xlsx(
            self.home / "worklist.xlsx",
            [[1, "Purnea Sadar", 1985, 5, 1, 15, "NEW"]],
        )
        make_thana_xlsx(self.home / "THANA_NO.xlsx", [["Purnea Sadar", "Krityanand Nagar", "341", "Banaili"]])

    def tearDown(self):
        self._tmp.cleanup()

    def test_rerun_after_stage2_crash_picks_prior_local_unsubmitted_deeds_first(self):
        out_dir = self.home / "downloads"
        state_file = out_dir / "state.json"
        state = State(state_file)
        record = {
            "office": "Purnea Sadar",
            "volume_year": "1985",
            "volume_no": "5",
            "book_no": "1",
        }
        from automation_engine.state import volume_signature

        sig = volume_signature(
            record["office"],
            record["volume_year"],
            record["volume_no"],
            record["book_no"],
        )
        local_deeds = [str(d) for d in range(101, 111)]
        remote_deeds = [str(d) for d in range(111, 116)]
        all_pending = local_deeds + remote_deeds

        # Simulate prior interrupted Stage 2 crash: 101..110 PDFs exist locally,
        # AND state.json had attempts >= MAX_DEED_ATTEMPTS / extraction_failed.
        for d in local_deeds:
            _make_1page_pdf(out_dir / f"deed_{d}_1985_vol5" / f"5_{d}_1985.pdf")
            for _ in range(5):
                state.mark(sig, d, "extraction_failed", "Simulated prior Stage 2 crash")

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

        class _Page:
            url = "https://portal/digitize/metaDataCreation"

            def on(self, *_a):
                return None

            def evaluate(self, _js):
                return "ok-token"

            def locator(self, sel, **_kw):
                return _Loc(visible=(sel in ("#deed_status", "#deed_no")))

            def go_back(self, wait_until=None):
                return None

            def wait_for_timeout(self, _ms):
                return None

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        stage2_inputs = []
        filled_deeds = []
        portal_downloads = []

        def fake_download_selected(_page, item, _row_cells, _list_status):
            portal_downloads.append(item)
            raise AssertionError(f"Should not download fresh deed {item} while local unsubmitted PDFs remain")

        def fake_run_batch(pdfs, **_kw):
            stage2_inputs.append([Path(p).name for p in pdfs])
            for p in pdfs:
                p = Path(p)
                (p.parent / f"{p.stem}_extracted.json").write_text(
                    json.dumps(
                        {
                            "Presentation Date": "10-01-1985",
                            "Registration Date": "12-01-1985",
                            "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
                            "Properties": [["Banaili", "", "22", "45"]],
                        }
                    ),
                    encoding="utf-8",
                )
            return batch_extract.BatchExtractionSummary(
                submitted_pdfs=[Path(p).resolve() for p in pdfs],
                succeeded_pdfs=[Path(p).resolve() for p in pdfs],
            )

        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "1985",
                "LIST_ORDER": "P,I",
                "AUTO_SUBMIT": "true",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _Page())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1985", "5", "1"]), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(deed, "reload_list", side_effect=lambda _p, st: deed.ListResult(True, all_pending if st == "P" else [])), \
             mock.patch.object(deed, "_download_selected", side_effect=fake_download_selected), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", side_effect=lambda _p, it: filled_deeds.append(it.deed)), \
             mock.patch.object(batch_runner, "fill_all", return_value=[]), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res = batch_runner.run_batch(target_deeds=10)

        self.assertEqual(res["filled"], 10)
        self.assertEqual(portal_downloads, [])
        self.assertEqual(filled_deeds, local_deeds)
        self.assertEqual(stage2_inputs, [[f"5_{d}_1985.pdf" for d in local_deeds]])


class FastSessionLogoutAndLoginTests(unittest.TestCase):
    def test_go_back_and_reload_list_raise_session_lost_immediately(self):
        class _Loc:
            def __init__(self, visible=False):
                self._v = visible

            def is_visible(self):
                return self._v

            def wait_for(self, state=None, timeout=None):
                if not self._v:
                    raise deed.PWTimeout("not visible")

            def count(self):
                return 0

            @property
            def first(self):
                return self

        class _LoggedOutPage:
            def __init__(self):
                self.url = "https://portal/digitize/metaDataCreation"

            def locator(self, sel, **_kw):
                if self.url.endswith("users/login"):
                    return _Loc(visible=(sel in ("#user_name", "#txtCaptcha")))
                return _Loc(visible=False)

            def evaluate(self, _js):
                return None

            def go_back(self, wait_until=None):
                self.url = "https://portal/users/login"

            def wait_for_timeout(self, _ms):
                return None

        page = _LoggedOutPage()
        record = {"office": "Purnea", "volume_year": "1985", "volume_no": "5", "book_no": "1"}

        t0 = time.monotonic()
        with self.assertRaises(SessionLost):
            batch_runner._go_back_to_search_index(page, record, search_index_timeout_ms=25000)
        self.assertLess(time.monotonic() - t0, 1.5)

        t1 = time.monotonic()
        with self.assertRaises(SessionLost):
            batch_runner._ensure_search_index_after_fill(page, record, search_index_timeout_ms=25000, failed=False)
        self.assertLess(time.monotonic() - t1, 1.5)

        t2 = time.monotonic()
        with self.assertRaises(SessionLost):
            deed.reload_list(page, "P")
        self.assertLess(time.monotonic() - t2, 1.5)

    def test_wait_for_login_fails_fast_on_alert_and_succeeds_fast_on_token(self):
        class _Loc:
            def __init__(self, visible=False, val=""):
                self._v = visible
                self._val = val

            def is_visible(self):
                return self._v

            def input_value(self):
                return self._val

            @property
            def first(self):
                return self

        class _LoginRacePage:
            def __init__(self, scenario):
                self.scenario = scenario
                self.url = "https://portal/users/login"
                self.listeners = {}

            def on(self, event, fn):
                self.listeners.setdefault(event, []).append(fn)

            def remove_listener(self, event, fn):
                if event in self.listeners and fn in self.listeners[event]:
                    self.listeners[event].remove(fn)

            def get_by_text(self, *_a, **_kw):
                return _Loc(visible=False)

            def locator(self, sel, **_kw):
                if sel == "#user_name":
                    return _Loc(visible=(self.url.endswith("users/login")), val="user")
                return _Loc(visible=False)

            def evaluate(self, _js):
                return "jwt-tok" if self.scenario == "ok" and self.ticks >= 1 else None

            def wait_for_timeout(self, _ms):
                self.ticks = getattr(self, "ticks", 0) + 1
                if self.scenario == "alert" and self.ticks == 1:
                    dlg = SimpleNamespace(message="Invalid Captcha code")
                    for fn in list(self.listeners.get("dialog", [])):
                        fn(dlg)

        with mock.patch.object(login, "LOGIN_WAIT_SECONDS", 20.0):
            t0 = time.monotonic()
            res_alert = login._wait_for_login(_LoginRacePage("alert"))
            self.assertFalse(res_alert)
            self.assertLess(time.monotonic() - t0, 1.5)

            t1 = time.monotonic()
            res_ok = login._wait_for_login(_LoginRacePage("ok"))
            self.assertTrue(res_ok)
            self.assertLess(time.monotonic() - t1, 1.5)

    def test_ocr_model_cached_across_relogins(self):
        with mock.patch.object(login, "_dd", None), \
             mock.patch("ddddocr.DdddOcr", side_effect=["MODEL_INSTANCE"]) as ocr_ctor, \
             mock.patch.object(login, "log") as log_mock:
            first = login._get_ocr()
            second = login._get_ocr()

        self.assertEqual(first, "MODEL_INSTANCE")
        self.assertEqual(second, "MODEL_INSTANCE")
        ocr_ctor.assert_called_once()
        msgs = [c.args[0] for c in log_mock.call_args_list]
        self.assertIn("OCR: loading model (one-time)", msgs)
        self.assertIn("OCR: reusing cached model", msgs)


class BatchExtractProgressLoggingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.out_dir = self.root / "output"
        self.crops_dir = self.root / "crops"
        self.dl_dir = self.root / "downloads"
        self.dl_dir.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_upload_create_poll_and_download_logs_with_and_without_stats(self):
        pdfs = [self.dl_dir / f"vol5_{i}_1985.pdf" for i in (1, 2)]
        for p in pdfs:
            _make_1page_pdf(p)
        crop_dir = self.crops_dir / "stub"
        crop_dir.mkdir(parents=True)

        class _Caches:
            def create(self, **_kw):
                return SimpleNamespace(name="cachedContents/prog-1", expire_time="2026-12-12T00:00:00Z")

            def delete(self, **_kw):
                return None

        class _Files:
            def upload(self, **_kw):
                return SimpleNamespace(name="files/in-1")

            def download(self, **_kw):
                lines = [
                    json.dumps({
                        "key": str(i),
                        "response": {
                            "candidates": [{
                                "content": {"parts": [{"text": '{"Presentation Date": "01-01-1985"}'}]},
                                "finishReason": "STOP",
                            }],
                            "usageMetadata": {
                                "promptTokenCount": 5000,
                                "cachedContentTokenCount": 3000,
                                "candidatesTokenCount": 40,
                                "thoughtsTokenCount": 0,
                                "totalTokenCount": 5040,
                            },
                        },
                    })
                    for i in range(2)
                ]
                return "\n".join(lines).encode("utf-8")

        poll_states = iter([
            SimpleNamespace(state=SimpleNamespace(name="JOB_STATE_RUNNING")),
            SimpleNamespace(
                state=SimpleNamespace(name="JOB_STATE_RUNNING"),
                batch_stats=SimpleNamespace(
                    request_count=2,
                    successful_request_count=1,
                    failed_request_count=0,
                ),
            ),
            SimpleNamespace(
                state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
                completion_stats=SimpleNamespace(
                    successful_count=2,
                    failed_count=0,
                    incomplete_count=0,
                ),
                dest=SimpleNamespace(file_name="files/out-1"),
            ),
        ])

        class _Batches:
            def create(self, **_kw):
                return SimpleNamespace(name="batches/prog-job-1")

            def get(self, **_kw):
                return next(poll_states)

        fake_client = SimpleNamespace(
            caches=_Caches(),
            files=_Files(),
            batches=_Batches(),
            models=SimpleNamespace(count_tokens=lambda **_kw: SimpleNamespace(total_tokens=2048)),
        )

        emitted: list[str] = []
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
             mock.patch.object(batch_extract, "_emit", side_effect=emitted.append), \
             mock.patch.object(batch_extract, "_sleep_interruptible", return_value=None), \
             mock.patch.object(processor, "OUTPUT_DIR", self.out_dir), \
             mock.patch.object(processor, "CROPS_DIR", self.crops_dir), \
             mock.patch.object(processor, "load_prompt", return_value="Prompt text"), \
             mock.patch.object(processor, "prepare_crops", return_value=(crop_dir, 1)), \
             mock.patch.object(processor, "build_contents", return_value=(["IMG"], 1)):
            summary = batch_extract.run_batch_extraction(pdfs=pdfs, client=fake_client, poll_seconds=1, chunk_size=50)

        self.assertEqual(len(summary.succeeded_pdfs), 2)
        joined = "\n".join(emitted)
        self.assertIn("Uploading chunk 1/1 JSONL (", joined)
        self.assertIn("to Gemini Files API...", joined)
        self.assertIn("Uploaded chunk 1/1 -> files/in-1 in ", joined)
        self.assertIn("Creating Gemini Batch job for chunk 1/1 (2 requests)...", joined)
        # Poll #1 has no stats -> no progress suffix
        poll1_lines = [line for line in emitted if "poll #1 |" in line]
        self.assertEqual(len(poll1_lines), 1)
        self.assertNotIn("progress:", poll1_lines[0])
        # Poll #2 and #3 include progress counts
        self.assertTrue(any("poll #2 | elapsed " in line and "| progress: 1/2 (failed: 0)" in line for line in emitted))
        self.assertTrue(any("poll #3 | elapsed " in line and "| progress: 2/2 (failed: 0)" in line for line in emitted))
        # Result download logs
        self.assertIn("Downloading batch results from files/out-1...", emitted)
        self.assertTrue(any(line.startswith("Downloaded ") and "(2 record(s)) in " in line for line in emitted))

    def test_wait_for_batch_emits_poll_elapsed_and_stats(self):
        polls = iter([
            SimpleNamespace(state=SimpleNamespace(name="JOB_STATE_PENDING")),
            SimpleNamespace(
                state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
                batch_stats=SimpleNamespace(request_count=5, successful_request_count=5, failed_request_count=0),
                dest=SimpleNamespace(file_name="files/res-5"),
            ),
        ])
        client = SimpleNamespace(batches=SimpleNamespace(get=lambda **_kw: next(polls)))
        emitted: list[str] = []
        with mock.patch.object(batch_extract, "_emit", side_effect=emitted.append), \
             mock.patch.object(batch_extract.time, "sleep", return_value=None):
            job = batch_extract.wait_for_batch(client, "batches/5", poll_seconds=1)

        self.assertEqual(job.dest.file_name, "files/res-5")
        self.assertEqual(len(emitted), 2)
        self.assertIn("Batch status   : JOB_STATE_PENDING | poll #1 | elapsed ", emitted[0])
        self.assertNotIn("progress:", emitted[0])
        self.assertIn("Batch status   : JOB_STATE_SUCCEEDED | poll #2 | elapsed ", emitted[1])
        self.assertIn("| progress: 5/5 (failed: 0)", emitted[1])


class DownloadsStemReuseAndStage2ExclusionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "data"
        (self.home / "downloads").mkdir(parents=True)
        (self.home / "returned_data").mkdir(parents=True)

        make_worklist_xlsx(
            self.home / "worklist.xlsx",
            [[1, "Purnea Sadar", 1985, 5, 1, 20, "NEW"]],
        )
        make_thana_xlsx(self.home / "THANA_NO.xlsx", [["Purnea Sadar", "Krityanand Nagar", "341", "Banaili"]])

    def tearDown(self):
        self._tmp.cleanup()

    def test_stem_scan_reuses_portal_vol_id_deficit_downloads_only_missing_and_excludes_valid_json(self):
        from automation_engine.excel import thana, worklist

        out_dir = self.home / "downloads"
        all_pending = [str(d) for d in range(101, 113)]  # 12 pending on portal, target_deeds=10

        # 101..105 already exist under portal vol_id=87 (differs from worklist volume_no=5!) without meta.json
        for d in range(101, 106):
            folder = out_dir / f"deed_{d}_1985_vol87"
            _make_1page_pdf(folder / f"87_{d}_1985.pdf")
        valid_extracted = {
            "Presentation Date": "10-01-1985",
            "Registration Date": "12-01-1985",
            "Parties": [["Executant", "Ram", "Shyam"], ["Claimant", "Mohan", "Sohan"]],
            "Properties": [["Banaili", "", "22", "45"]],
        }
        # 101..103 have valid _extracted.json; 104 has corrupt/empty _extracted.json -> MUST NOT skip Stage 2!
        for d in range(101, 104):
            (out_dir / f"deed_{d}_1985_vol87" / f"87_{d}_1985_extracted.json").write_text(
                json.dumps(valid_extracted), encoding="utf-8"
            )
        (out_dir / "deed_104_1985_vol87" / "87_104_1985_extracted.json").write_text("", encoding="utf-8")

        class _Loc:
            def __init__(self, visible=False, inner=""):
                self._v = visible
                self._inner = inner

            def click(self, timeout=None):
                return None

            def wait_for(self, state=None, timeout=None):
                return None

            def is_visible(self):
                return self._v

            def count(self):
                return 0

            def inner_text(self):
                return self._inner

            @property
            def first(self):
                return self

        class _SugItem:
            def __init__(self, label):
                self._label = label

            def wait_for(self, state=None, timeout=None):
                return None

            def inner_text(self):
                return self._label

        class _Page:
            url = "https://portal/digitize/metaDataCreation"

            def on(self, *_a):
                return None

            def locator(self, sel, has_text=None, **_kw):
                if "#deed_suggestions" in sel and has_text is not None:
                    digits = "".join(ch for ch in getattr(has_text, "pattern", "") if ch.isdigit())
                    return _SugItem(digits)
                return _Loc(visible=(sel in ("#deed_status", "#deed_no")))

            def go_back(self, wait_until=None):
                return None

            def wait_for_timeout(self, _ms):
                return None

        fake_pw_cm = mock.MagicMock()
        fake_pw_cm.__enter__.return_value = SimpleNamespace()
        fake_pw_cm.__exit__.return_value = False

        downloaded_labels = []
        stage2_names = []
        filled_deeds = []

        def fake_download_selected(_page, item, row_cells, status):
            lbl = item.inner_text().strip()
            assert int(lbl) >= 106, f"Must not re-download local PDF for deed {lbl}"
            downloaded_labels.append(lbl)
            folder = out_dir / f"deed_{lbl}_1985_vol87"
            _make_1page_pdf(folder / f"87_{lbl}_1985.pdf")
            (folder / "meta.json").write_text(
                json.dumps(
                    {
                        "volume_id": "87",
                        "doct_no": lbl,
                        "presentation_year": "1985",
                        "list_row": row_cells,
                        "list_status": status,
                    }
                ),
                encoding="utf-8",
            )
            return folder

        def fake_run_batch(pdfs, **_kw):
            stage2_names.extend(Path(p).name for p in pdfs)
            for p in pdfs:
                p = Path(p)
                (p.parent / f"{p.stem}_extracted.json").write_text(json.dumps(valid_extracted), encoding="utf-8")
            return batch_extract.BatchExtractionSummary(
                submitted_pdfs=[Path(p).resolve() for p in pdfs],
                succeeded_pdfs=[Path(p).resolve() for p in pdfs],
            )

        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "1985",
                "LIST_ORDER": "P",
                "AUTO_SUBMIT": "true",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _Page())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1985", "5", "1"]), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(deed, "reload_list", return_value=deed.ListResult(True, all_pending)), \
             mock.patch.object(deed, "_download_selected", side_effect=fake_download_selected), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=fake_run_batch), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", side_effect=lambda _p, it: filled_deeds.append(it.deed)), \
             mock.patch.object(batch_runner, "fill_all", return_value=[]), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res = batch_runner.run_batch(target_deeds=10)

        # 5 reused (101..105) + 5 newly downloaded (106..110) = 10 total; 111..112 untouched
        self.assertEqual(downloaded_labels, ["106", "107", "108", "109", "110"])
        # Stage 2 excluded 101..103 (valid JSON), kept 104 (empty JSON) + 105 + 106..110 = 7 PDFs
        self.assertEqual(
            stage2_names,
            [
                "87_104_1985.pdf",
                "87_105_1985.pdf",
                "87_106_1985.pdf",
                "87_107_1985.pdf",
                "87_108_1985.pdf",
                "87_109_1985.pdf",
                "87_110_1985.pdf",
            ],
        )
        self.assertEqual(filled_deeds, [str(d) for d in range(101, 111)])
        self.assertEqual(res["filled"], 10)

        # Second scenario: reset state & all 10 already have valid PDF + valid _extracted.json -> 0 downloads & Stage 2 completely skipped
        (out_dir / "state.json").unlink(missing_ok=True)
        (self.home / "returned_data" / "batch_done.json").unlink(missing_ok=True)
        (self.home / "returned_data" / "batch_download_state.json").unlink(missing_ok=True)
        filled_all_10 = []
        with mock.patch.dict(
            os.environ,
            {
                "AUTOMATION_HOME": str(self.home),
                "RETURNED_DIR": str(self.home / "returned_data"),
                "ONLY_VOLUMES": "5",
                "ONLY_YEAR": "1985",
                "LIST_ORDER": "P",
                "AUTO_SUBMIT": "true",
            },
        ), \
             mock.patch.object(worklist, "WORKLIST_FILE", self.home / "worklist.xlsx"), \
             mock.patch.object(worklist, "WORKLIST_JSON", self.home / "returned_data" / "worklist.json"), \
             mock.patch.object(thana, "THANA_FILE", self.home / "THANA_NO.xlsx"), \
             mock.patch.object(deed, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "OUT_DIR", out_dir), \
             mock.patch.object(batch_runner, "sync_playwright", return_value=fake_pw_cm), \
             mock.patch.object(batch_runner, "launch_or_attach", return_value=(None, _Page())), \
             mock.patch.object(batch_runner, "login", return_value=True), \
             mock.patch.object(batch_runner, "dl_open_volume", return_value=["1", "Purnea Sadar", "1985", "5", "1"]), \
             mock.patch.object(batch_runner, "return_to_list", return_value=None), \
             mock.patch.object(deed, "reload_list", return_value=deed.ListResult(True, all_pending)), \
             mock.patch.object(deed, "_download_selected", side_effect=AssertionError("Must download 0 PDFs")), \
             mock.patch.object(batch_runner, "run_batch_extraction", side_effect=AssertionError("Must skip Stage 2")), \
             mock.patch.object(batch_runner, "_open_deed_form_on_search_index", side_effect=lambda _p, it: filled_all_10.append(it.deed)), \
             mock.patch.object(batch_runner, "fill_all", return_value=[]), \
             mock.patch.object(batch_runner, "submit_deed", return_value=None), \
             mock.patch.object(batch_runner, "_ensure_search_index_after_fill", return_value=None):
            res2 = batch_runner.run_batch(target_deeds=10)
        self.assertEqual(filled_all_10, [str(d) for d in range(101, 111)])
        self.assertEqual(res2["filled"], 10)
        self.assertEqual(res2["extracted"], 10)

    def test_find_existing_deed_rejects_empty_or_non_pdf_and_validates_extracted_json(self):
        out_dir = self.home / "downloads"
        sig = "purnea sadar|1985|5|1"

        empty_folder = out_dir / "deed_201_1985_vol87"
        empty_folder.mkdir(parents=True, exist_ok=True)
        (empty_folder / "87_201_1985.pdf").write_bytes(b"")
        self.assertIsNone(deed.find_existing_deed(out_dir, sig, "201"))

        bad_folder = out_dir / "deed_202_1985_vol87"
        bad_folder.mkdir(parents=True, exist_ok=True)
        (bad_folder / "87_202_1985.pdf").write_bytes(b"<html>not a pdf</html>")
        self.assertIsNone(deed.find_existing_deed(out_dir, sig, "202"))

        good_folder = out_dir / "deed_203_1985_vol87"
        good_pdf = good_folder / "87_203_1985.pdf"
        _make_1page_pdf(good_pdf)
        self.assertEqual(deed.find_existing_deed(out_dir, sig, "203"), (good_folder, good_pdf))

        json_path = good_folder / "87_203_1985_extracted.json"
        self.assertFalse(batch_extract.has_valid_extracted_json(good_pdf))
        json_path.write_text("", encoding="utf-8")
        self.assertFalse(batch_extract.has_valid_extracted_json(good_pdf))
        json_path.write_text("{invalid json", encoding="utf-8")
        self.assertFalse(batch_extract.has_valid_extracted_json(good_pdf))
        json_path.write_text("null", encoding="utf-8")
        self.assertFalse(batch_extract.has_valid_extracted_json(good_pdf))
        json_path.write_text('{"Presentation Date": "10-01-1985"}', encoding="utf-8")
        self.assertTrue(batch_extract.has_valid_extracted_json(good_pdf))


if __name__ == "__main__":
    unittest.main(verbosity=2)
