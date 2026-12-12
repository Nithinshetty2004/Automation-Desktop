from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from google import genai
from google.genai import types

from . import control
from .pdf import data_processor as processor
from .util import log


POLL_SECONDS = 30
DEFAULT_CACHE_TTL = "86400s"
DEFAULT_CHUNK_SIZE = 50
TRANSIENT_BACKOFFS = (5, 10)
BATCH_RATE_FACTOR = 0.5
BATCH_CACHE_READ_FACTORS = {
    # Gemini 3.1 Pro Preview uses its Standard cached-input rate on Batch.
    "gemini-3.1-pro-preview": 0.20,
}

try:
    import httpx
    _HTTPX_ERRORS: tuple[type[BaseException], ...] = (
        httpx.RemoteProtocolError,
        httpx.ReadTimeout,
        httpx.ConnectError,
        httpx.WriteTimeout,
    )
except ImportError:
    _HTTPX_ERRORS = ()

TRANSIENT_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    *_HTTPX_ERRORS,
    ConnectionResetError,
    TimeoutError,
)


def _env_chunk_size() -> int:
    raw = os.getenv("BATCH_CHUNK_SIZE", str(DEFAULT_CHUNK_SIZE)).strip()
    if not raw:
        return DEFAULT_CHUNK_SIZE
    try:
        return max(1, int(raw))
    except ValueError as exc:
        raise ValueError(f"BATCH_CHUNK_SIZE must be a positive integer, got {raw!r}") from exc


BATCH_CHUNK_SIZE = _env_chunk_size()


@dataclass
class BatchExtractionSummary:
    submitted_pdfs: list[Path] = field(default_factory=list)
    succeeded_pdfs: list[Path] = field(default_factory=list)
    failed_pdfs: list[tuple[Path, str]] = field(default_factory=list)
    total_inr: float = 0.0
    unpriced: int = 0
    elapsed: float | None = None
    job_name: str = ""
    job_names: list[str] = field(default_factory=list)
    cache_name: str = ""


def _emit(msg: str) -> None:
    log(msg)


def has_valid_extracted_json(pdf_path: Path) -> bool:
    """Return True only when `<stem>_extracted.json` exists, is non-empty, and parses as JSON dict/list."""
    json_path = Path(pdf_path).parent / f"{Path(pdf_path).stem}_extracted.json"
    try:
        if not json_path.is_file() or json_path.stat().st_size <= 0:
            return False
        parsed = json.loads(json_path.read_text(encoding="utf-8"))
        return isinstance(parsed, (dict, list))
    except (OSError, ValueError, TypeError):
        return False


def list_pdfs(input_path: str | Path, limit: int | None = None) -> list[Path]:
    input_path = Path(input_path).resolve()

    if not input_path.exists():
        raise FileNotFoundError(f"Input path not found: {input_path}")

    if (
        input_path.is_file()
        and input_path.suffix.lower() == ".pdf"
        and "_unrepaired" not in input_path.stem.lower()
    ):
        candidates = [input_path]
    elif input_path.is_dir():
        candidates = sorted(
            path for path in input_path.rglob("*")
            if path.is_file()
            and path.suffix.lower() == ".pdf"
            and "_unrepaired" not in path.stem.lower()
        )
    else:
        candidates = []

    unprocessed = [
        path for path in candidates
        if not has_valid_extracted_json(path)
    ]
    if limit is not None and limit > 0:
        return unprocessed[:limit]
    return unprocessed


def create_prompt_cache(client, model: str, prompt: str, ttl: str):
    cache = client.caches.create(
        model=model,
        config=types.CreateCachedContentConfig(
            display_name=f"deed-extraction-prompt-{int(time.time())}",
            system_instruction=prompt,
            ttl=ttl,
        ),
    )
    if not cache.name:
        raise RuntimeError("Gemini cache creation returned no cache name.")
    return cache


def build_request(prompt: str, model: str, contents, cached_content: str | None = None) -> dict:
    level = processor.thinking_chain(model)[0]
    config = processor.build_config(prompt, None, model, level)
    parts = [
        {"text": item} if isinstance(item, str)
        else item.model_dump(mode="json", by_alias=True, exclude_none=True)
        for item in contents
    ]

    config_fields = config.model_dump(
        mode="json", by_alias=True, exclude_none=True,
    )
    system_instruction = config_fields.pop("systemInstruction", None)
    request = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": config_fields,
    }
    if cached_content:
        request["cachedContent"] = cached_content
    elif system_instruction is not None:
        request["systemInstruction"] = types.Content(
            parts=[types.Part(text=system_instruction)],
        ).model_dump(mode="json", by_alias=True, exclude_none=True)
    return request


def _sleep_interruptible(seconds: float) -> None:
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        control.check_stop()
        step = min(1.0, remaining)
        time.sleep(step)
        remaining -= step


def _retry_transient(label: str, fn, backoffs: tuple[int, ...] = TRANSIENT_BACKOFFS):
    total_attempts = len(backoffs) + 1
    for attempt in range(1, total_attempts + 1):
        control.check_stop()
        try:
            return fn()
        except TRANSIENT_NETWORK_ERRORS as exc:
            if attempt >= total_attempts:
                _emit(f"{label} failed after {total_attempts} attempts: {exc!r}")
                raise
            delay = backoffs[attempt - 1]
            _emit(
                f"{label} transient error (attempt {attempt}/{total_attempts}): "
                f"{exc!r}; retrying in {delay}s"
            )
            _sleep_interruptible(delay)


def write_batch_input(
    pdfs: list[Path],
    prompt: str,
    model: str,
    temp_dir: str | Path,
    cached_content: str | None = None,
    filename: str = "batch_requests.jsonl",
):
    input_path = Path(temp_dir) / filename
    page_counts: dict[str, int] = {}

    with input_path.open("w", encoding="utf-8") as batch_file:
        for index, pdf_path in enumerate(pdfs):
            deed_dir = processor.CROPS_DIR / pdf_path.stem
            deed_dir.mkdir(parents=True, exist_ok=True)
            in_use_marker = deed_dir / f".active_{pdf_path.stem}.lock"
            in_use_marker.write_text(str(os.getpid()), encoding="utf-8")
            try:
                deed_dir, page_count = processor.prepare_crops(pdf_path)
                contents, image_count = processor.build_contents(deed_dir, model=model)
            finally:
                in_use_marker.unlink(missing_ok=True)
            key = str(index)
            page_counts[key] = page_count
            batch_file.write(
                json.dumps(
                    {
                        "key": key,
                        "request": build_request(
                            prompt, model, contents, cached_content=cached_content,
                        ),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            _emit(
                f"Prepared {pdf_path.name}: {page_count} page(s), "
                f"{image_count} image(s), request {key}"
            )

    return input_path, page_counts


def batch_cost(model: str, usage: dict):
    prices = processor.MODEL_PRICES.get(model)
    if prices is None:
        return None

    large_context = usage["input_tokens"] > 200_000
    input_rate = (
        prices.get("input_over_200k", prices["input"])
        if large_context else prices["input"]
    )
    output_rate = (
        prices.get("output_over_200k", prices["output"])
        if large_context else prices["output"]
    )
    cache_factor = BATCH_CACHE_READ_FACTORS.get(
        model,
        processor.MODEL_CACHE_READ_FACTORS.get(
            model, processor.DEFAULT_CACHE_READ_FACTOR,
        ),
    )
    batch_input_rate = input_rate * BATCH_RATE_FACTOR
    batch_output_rate = output_rate * BATCH_RATE_FACTOR
    fresh_input = max(0, usage["input_tokens"] - usage["cached_tokens"])
    input_usd = (
        fresh_input * batch_input_rate
        + usage["cached_tokens"] * batch_input_rate * cache_factor
    ) / 1_000_000
    output_usd = (
        usage["billable_output_tokens"] * batch_output_rate
    ) / 1_000_000
    total_usd = input_usd + output_usd

    return {
        "input_usd": input_usd,
        "output_usd": output_usd,
        "total_usd": total_usd,
        "total_inr": total_usd * processor.USD_TO_INR,
    }


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _stat_int(stats, *attr_names: str) -> int | None:
    if stats is None:
        return None
    for name in attr_names:
        val = stats.get(name) if isinstance(stats, dict) else getattr(stats, name, None)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                pass
    return None


def _extract_batch_stats(job) -> tuple[int, int, int] | None:
    """Safely extract (done, total, failed) request counts from job batch_stats/completion_stats."""
    stats = (
        getattr(job, "batch_stats", None)
        or getattr(job, "completion_stats", None)
        or getattr(job, "request_counts", None)
    )
    if stats is None:
        return None

    succeeded = _stat_int(
        stats,
        "successful_request_count",
        "succeeded_count",
        "completed_count",
        "successful_count",
    )
    failed = _stat_int(stats, "failed_request_count", "failed_count")
    total = _stat_int(stats, "request_count", "total_request_count", "total_count")
    pending = _stat_int(stats, "pending_request_count", "incomplete_count", "pending_count")

    if total is None and (succeeded is not None or failed is not None) and pending is not None:
        total = (succeeded or 0) + (failed or 0) + pending
    if total is None or total <= 0:
        return None
    if succeeded is None and failed is None:
        return None

    done = (succeeded or 0) + (failed or 0)
    return done, total, (failed or 0)


def _format_batch_status_line(state: str, poll_count: int, elapsed_s: float, job, prefix: str = "") -> str:
    base = (
        f"{prefix}Batch status   : {state or 'unknown'} | "
        f"poll #{poll_count} | elapsed {_format_elapsed(elapsed_s)}"
    )
    counts = _extract_batch_stats(job)
    if counts is not None:
        done, total, failed = counts
        base += f" | progress: {done}/{total} (failed: {failed})"
    return base


def wait_for_batch(client, job_name: str, poll_seconds: int):
    completed_states = {
        "JOB_STATE_SUCCEEDED",
        "JOB_STATE_FAILED",
        "JOB_STATE_CANCELLED",
        "JOB_STATE_EXPIRED",
    }

    poll_count = 0
    poll_start = time.monotonic()
    while True:
        control.check_stop()
        job = client.batches.get(name=job_name)
        poll_count += 1
        state = getattr(getattr(job, "state", None), "name", "")
        _emit(_format_batch_status_line(state, poll_count, time.monotonic() - poll_start, job))

        if state in completed_states:
            break
        if not state:
            raise RuntimeError(f"Batch job {job_name} returned no state.")
        # Sleep in 1s slices so graceful stop interrupts polling promptly
        for _ in range(max(1, int(poll_seconds))):
            control.check_stop()
            time.sleep(1)

    if state != "JOB_STATE_SUCCEEDED":
        raise RuntimeError(
            f"Batch job {job_name} ended in {state}: "
            f"{getattr(job, 'error', None)}"
        )

    return job


def read_batch_results(client, job) -> dict[str, dict]:
    result_name = getattr(getattr(job, "dest", None), "file_name", None)
    if not result_name:
        raise RuntimeError("Successful batch job has no result file.")

    _emit(f"Downloading batch results from {result_name}...")
    dl_start = time.monotonic()
    result_bytes = client.files.download(file=result_name)
    if not result_bytes:
        raise RuntimeError(f"Batch result file {result_name} was empty.")

    results: dict[str, dict] = {}
    for line_number, line in enumerate(result_bytes.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        record = json.loads(line)
        key = str(record.get("key", ""))
        if not key:
            raise ValueError(f"Batch result line {line_number} has no request key.")
        if key in results:
            raise ValueError(f"Duplicate result for request {key}.")
        results[key] = record

    size_mb = len(result_bytes) / (1024 * 1024)
    dl_secs = time.monotonic() - dl_start
    _emit(f"Downloaded {size_mb:.2f} MB ({len(results)} record(s)) in {dl_secs:.1f}s")
    return results


def response_from_record(response_data: dict):
    normalized = dict(response_data)
    usage_metadata = normalized.get("usageMetadata")
    if isinstance(usage_metadata, dict) and "serviceTier" in usage_metadata:
        normalized_usage = dict(usage_metadata)
        normalized_usage.pop("serviceTier")
        normalized["usageMetadata"] = normalized_usage
    return types.GenerateContentResponse.model_validate(normalized)


def cost_for_record(model: str, record: dict):
    response_data = record.get("response")
    if not isinstance(response_data, dict):
        return None
    response = response_from_record(response_data)
    return batch_cost(model, processor.get_usage(response))


def save_result(
    pdf_path: Path,
    model: str,
    record: dict,
    page_count: int,
    elapsed: float | None,
    explicit_cache: bool = True,
):
    error = record.get("error")
    response_data = record.get("response")
    if error or not isinstance(response_data, dict):
        raise RuntimeError(f"Batch request failed: {error or record}")

    response = response_from_record(response_data)
    usage = processor.get_usage(response)
    cost = batch_cost(model, usage)
    usage_csv = processor.append_usage_csv(
        processor.OUTPUT_DIR,
        model,
        pdf_path.name,
        usage,
        cost,
        elapsed,
        suffix="_batch",
    )

    cache_mode = "Explicit" if explicit_cache else "Implicit"
    if usage["cached_tokens"]:
        _emit(
            f"{cache_mode} cache HIT: {usage['cached_tokens']:,} cached token(s) "
            f"for {pdf_path.name}"
        )
    else:
        _emit(f"{cache_mode} cache miss: 0 cached tokens for {pdf_path.name}")

    level = processor.thinking_chain(model)[0]
    candidates = getattr(response, "candidates", None) or []
    finish = str(getattr(candidates[0], "finish_reason", "")) if candidates else ""
    if "MAX_TOKENS" in finish:
        _emit(
            f"WARNING: reply hit max_output_tokens "
            f"({processor.MAX_OUTPUT_TOKENS[level]}); it is likely truncated"
        )

    _emit(
        f"Usage {pdf_path.name}: input={usage['input_tokens']:,}, "
        f"cached={usage['cached_tokens']:,}, output={usage['output_tokens']:,}, "
        f"thinking={usage['thinking_tokens']:,}"
    )
    if cost:
        _emit(
            f"Batch cost {pdf_path.name}: ${cost['total_usd']:.8f} "
            f"(INR {cost['total_inr']:.6f})"
        )
    else:
        _emit(f"Pricing not configured for model {model}.")
    _emit(f"Usage report   : {usage_csv}")

    extracted_data = processor.parse_response(response.text, page_count=page_count)
    deed_output_path = pdf_path.parent / f"{pdf_path.stem}_extracted.json"
    central_output_path = processor.OUTPUT_DIR / model / f"{pdf_path.stem}.json"
    processor.save_json(deed_output_path, extracted_data)
    processor.save_json(central_output_path, extracted_data)
    return cost


def _collect_chunk_outcomes(
    chunk_pdfs: list[Path],
    page_counts: dict[str, int],
    results: dict[str, dict],
    resolved_model: str,
    elapsed: float | None,
    explicit_cache: bool,
    summary: BatchExtractionSummary,
) -> None:
    for index, pdf_path in enumerate(chunk_pdfs):
        record = results.get(str(index))
        if record is None:
            summary.failed_pdfs.append((pdf_path, "no matching batch result"))
            _emit(f"FAILED {pdf_path.name}: no matching batch result")
            continue
        try:
            cost = save_result(
                pdf_path,
                resolved_model,
                record,
                page_counts[str(index)],
                elapsed,
                explicit_cache=explicit_cache,
            )
            summary.succeeded_pdfs.append(pdf_path)
            if cost is None:
                summary.unpriced += 1
            else:
                summary.total_inr += cost["total_inr"]
        except Exception as exc:
            try:
                cost = cost_for_record(resolved_model, record)
            except Exception as cost_exc:
                _emit(
                    f"WARNING: could not calculate Batch cost for "
                    f"{pdf_path.name}: {cost_exc}"
                )
                cost = None
            if cost is not None:
                summary.total_inr += cost["total_inr"]
            else:
                summary.unpriced += 1
            summary.failed_pdfs.append((pdf_path, str(exc)))
            _emit(f"FAILED {pdf_path.name}: {exc}")


@dataclass
class _SubmittedChunk:
    chunk_index: int
    total_chunks: int
    pdfs: list[Path]
    page_counts: dict[str, int]
    job_name: str
    done: bool = False
    state: str = ""
    error: str = ""


def run_batch_extraction(
    pdfs: list[Path],
    model: str | None = None,
    explicit_cache: bool = True,
    cache_ttl: str = DEFAULT_CACHE_TTL,
    keep_cache: bool = False,
    poll_seconds: int = POLL_SECONDS,
    resume_job: str | None = None,
    client=None,
    chunk_size: int | None = None,
) -> BatchExtractionSummary:
    """Run Gemini Batch API extraction on `pdfs` with mandatory shared explicit prompt cache."""
    if not explicit_cache:
        raise ValueError("Explicit prompt cache is mandatory and cannot be disabled.")

    resolved_model = (model or os.getenv("GEMINI_MODEL", "") or processor.DEFAULT_MODEL).strip()
    api_key = os.getenv("GEMINI_API_KEY", "").strip() or processor.API_KEY
    if client is None and not api_key:
        raise RuntimeError("GEMINI_API_KEY missing from .env")

    resolved_chunk_size = max(1, int(chunk_size if chunk_size is not None else _env_chunk_size()))
    existing_pdfs = [Path(p).resolve() for p in pdfs if Path(p).is_file()]
    if resume_job:
        target_pdfs = existing_pdfs
    else:
        target_pdfs = [
            p for p in existing_pdfs if not (p.parent / f"{p.stem}_extracted.json").exists()
        ]
        skipped = len(existing_pdfs) - len(target_pdfs)
        if skipped:
            _emit(f"Skipped {skipped} already-extracted PDF(s) (existing *_extracted.json).")

    summary = BatchExtractionSummary(submitted_pdfs=list(target_pdfs))
    if not target_pdfs:
        _emit("No unextracted PDFs remaining; skipping prompt cache and Batch job creation.")
        return summary

    if poll_seconds < 1:
        raise ValueError("poll_seconds must be at least 1")

    client = client or genai.Client(api_key=api_key)
    processor.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _emit(f"Model          : {resolved_model}")
    _emit("Pricing        : Batch tier")
    _emit("Explicit cache : MANDATORY (enabled)")

    if resume_job:
        _emit(f"Recovering job : {resume_job}")
        summary.job_name = resume_job
        summary.job_names = [resume_job]
        page_counts = {}
        for index, pdf_path in enumerate(target_pdfs):
            _, page_count = processor.prepare_crops(pdf_path)
            page_counts[str(index)] = page_count
        completed_job = wait_for_batch(client, resume_job, poll_seconds)
        results = read_batch_results(client, completed_job)
        summary.elapsed = None
        _collect_chunk_outcomes(
            target_pdfs, page_counts, results, resolved_model, None, explicit_cache, summary
        )
    else:
        prompt = processor.load_prompt()
        processor.validate_prompt_token_floor(client, resolved_model, prompt)
        pdf_chunks = [
            target_pdfs[i : i + resolved_chunk_size]
            for i in range(0, len(target_pdfs), resolved_chunk_size)
        ]
        total_chunks = len(pdf_chunks)
        _emit(
            f"Submitting {len(target_pdfs)} PDF(s) through the Gemini Batch API "
            f"in {total_chunks} chunk(s) (chunk_size={resolved_chunk_size})"
        )

        cache = None
        start_time = time.monotonic()
        completed_states = {
            "JOB_STATE_SUCCEEDED",
            "JOB_STATE_FAILED",
            "JOB_STATE_CANCELLED",
            "JOB_STATE_EXPIRED",
        }
        try:
            cache = create_prompt_cache(
                client, resolved_model, prompt, cache_ttl,
            )
            summary.cache_name = cache.name
            _emit(
                f"Explicit cache : {cache.name} "
                f"(expires: {getattr(cache, 'expire_time', 'unknown')})"
            )

            submitted_chunks: list[_SubmittedChunk] = []
            with tempfile.TemporaryDirectory(prefix="gemini_batch_") as temp_dir:
                for chunk_idx, chunk_pdfs in enumerate(pdf_chunks, 1):
                    control.check_stop()
                    jsonl_name = (
                        f"batch_requests_chunk_{chunk_idx}.jsonl"
                        if total_chunks > 1
                        else "batch_requests.jsonl"
                    )
                    input_file, page_counts = write_batch_input(
                        chunk_pdfs,
                        prompt,
                        resolved_model,
                        temp_dir,
                        cached_content=cache.name,
                        filename=jsonl_name,
                    )
                    size_mb = input_file.stat().st_size / (1024 * 1024)
                    if total_chunks > 1:
                        _emit(f"Chunk {chunk_idx}/{total_chunks} JSONL size: {size_mb:.2f} MB ({len(chunk_pdfs)} requests)")
                    else:
                        _emit(f"Batch JSONL size: {size_mb:.2f} MB ({len(chunk_pdfs)} requests)")

                    try:
                        display_tag = (
                            f"deed-extraction-chunk-{chunk_idx}"
                            if total_chunks > 1
                            else "deed-extraction-batch-input"
                        )
                        _emit(
                            f"Uploading chunk {chunk_idx}/{total_chunks} JSONL "
                            f"({size_mb:.2f} MB) to Gemini Files API..."
                        )
                        upload_start = time.monotonic()
                        uploaded_file = _retry_transient(
                            f"Chunk {chunk_idx}/{total_chunks} files.upload",
                            lambda _f=input_file, _tag=display_tag: client.files.upload(
                                file=str(_f),
                                config=types.UploadFileConfig(
                                    display_name=_tag,
                                    mime_type="jsonl",
                                ),
                            ),
                        )
                        if not uploaded_file.name:
                            raise RuntimeError("Gemini file upload returned no file name.")
                        _emit(
                            f"Uploaded chunk {chunk_idx}/{total_chunks} -> "
                            f"{uploaded_file.name} in {time.monotonic() - upload_start:.1f}s"
                        )

                        job_display = (
                            f"deed-extraction-c{chunk_idx}-{int(time.time())}"
                            if total_chunks > 1
                            else f"deed-extraction-{int(time.time())}"
                        )
                        _emit(
                            f"Creating Gemini Batch job for chunk {chunk_idx}/{total_chunks} "
                            f"({len(chunk_pdfs)} requests)..."
                        )
                        batch_job = _retry_transient(
                            f"Chunk {chunk_idx}/{total_chunks} batches.create",
                            lambda _src=uploaded_file.name, _disp=job_display: client.batches.create(
                                model=resolved_model,
                                src=_src,
                                config=types.CreateBatchJobConfig(display_name=_disp),
                            ),
                        )
                        if not batch_job.name:
                            raise RuntimeError("Gemini Batch API returned no job name.")
                    except Exception as exc:
                        if total_chunks == 1:
                            raise
                        _emit(f"Chunk {chunk_idx}/{total_chunks} submission FAILED: {exc}")
                        for p in chunk_pdfs:
                            summary.failed_pdfs.append((p, f"chunk {chunk_idx} submission failed: {exc}"))
                        continue

                    chunk_obj = _SubmittedChunk(
                        chunk_index=chunk_idx,
                        total_chunks=total_chunks,
                        pdfs=chunk_pdfs,
                        page_counts=page_counts,
                        job_name=batch_job.name,
                    )
                    submitted_chunks.append(chunk_obj)
                    summary.job_names.append(batch_job.name)
                    if not summary.job_name:
                        summary.job_name = batch_job.name
                    _emit(f"Batch job      : {batch_job.name} (chunk {chunk_idx}/{total_chunks})")

            if total_chunks > 1 and not submitted_chunks:
                raise RuntimeError("All Batch chunk submissions failed.")

            # Concurrent poll loop across all submitted chunks (single shared cache kept alive)
            poll_count = 0
            poll_start = time.monotonic()
            while any(not ch.done for ch in submitted_chunks):
                control.check_stop()
                poll_count += 1
                poll_elapsed = time.monotonic() - poll_start
                running_cnt = 0
                succeeded_cnt = sum(1 for ch in submitted_chunks if ch.done and ch.state == "JOB_STATE_SUCCEEDED")
                failed_cnt = sum(1 for ch in submitted_chunks if ch.done and ch.state != "JOB_STATE_SUCCEEDED")

                for ch in submitted_chunks:
                    if ch.done:
                        continue
                    control.check_stop()
                    try:
                        job = _retry_transient(
                            f"Batch poll {ch.job_name}",
                            lambda _name=ch.job_name: client.batches.get(name=_name),
                        )
                    except TRANSIENT_NETWORK_ERRORS as poll_exc:
                        _emit(f"WARNING: poll for {ch.job_name} had transient error ({poll_exc!r}); will retry next cycle")
                        running_cnt += 1
                        continue
                    state = getattr(getattr(job, "state", None), "name", "")
                    ch.state = state
                    prefix = f"Chunk {ch.chunk_index}/{total_chunks} | " if total_chunks > 1 else ""
                    _emit(_format_batch_status_line(state, poll_count, time.monotonic() - poll_start, job, prefix=prefix))

                    if state not in completed_states:
                        if not state:
                            if total_chunks == 1:
                                raise RuntimeError(f"Batch job {ch.job_name} returned no state.")
                            ch.done = True
                            ch.state = "UNKNOWN"
                            failed_cnt += 1
                            for p in ch.pdfs:
                                summary.failed_pdfs.append((p, f"Batch job {ch.job_name} returned no state."))
                        else:
                            running_cnt += 1
                        continue

                    ch.done = True
                    if state == "JOB_STATE_SUCCEEDED":
                        succeeded_cnt += 1
                        try:
                            chunk_results = read_batch_results(client, job)
                            chunk_elapsed = time.monotonic() - start_time
                            _collect_chunk_outcomes(
                                ch.pdfs,
                                ch.page_counts,
                                chunk_results,
                                resolved_model,
                                chunk_elapsed,
                                explicit_cache,
                                summary,
                            )
                        except Exception as read_exc:
                            if total_chunks == 1:
                                raise
                            _emit(f"FAILED chunk {ch.chunk_index}/{total_chunks} ({ch.job_name}): {read_exc}")
                            for p in ch.pdfs:
                                summary.failed_pdfs.append((p, str(read_exc)))
                    else:
                        err = getattr(job, "error", None)
                        if total_chunks == 1:
                            raise RuntimeError(f"Batch job {ch.job_name} ended in {state}: {err}")
                        failed_cnt += 1
                        _emit(f"FAILED chunk {ch.chunk_index}/{total_chunks} ({ch.job_name}) ended in {state}: {err}")
                        for p in ch.pdfs:
                            summary.failed_pdfs.append((p, f"Batch job {ch.job_name} ended in {state}: {err}"))

                if total_chunks > 1:
                    _emit(
                        f"Batch chunks: {succeeded_cnt}/{len(submitted_chunks)} succeeded, "
                        f"{running_cnt} running, {failed_cnt} failed | "
                        f"poll #{poll_count} | elapsed {_format_elapsed(poll_elapsed)}"
                    )

                if any(not ch.done for ch in submitted_chunks):
                    _sleep_interruptible(poll_seconds)
        finally:
            if cache and not keep_cache:
                try:
                    client.caches.delete(name=cache.name)
                    _emit(f"Deleted cache  : {cache.name}")
                except Exception as exc:
                    _emit(f"WARNING: failed to delete cache {cache.name}: {exc}")

        summary.elapsed = time.monotonic() - start_time

    elapsed = summary.elapsed
    if elapsed is None:
        _emit("Batch elapsed  : unavailable (resumed existing job)")
    else:
        _emit(f"Batch elapsed  : {elapsed:.2f} seconds")
    _emit(f"Succeeded      : {len(summary.succeeded_pdfs)}")
    _emit(f"Failed         : {len(summary.failed_pdfs)}")
    if summary.unpriced:
        _emit(f"Total INR      : INCOMPLETE ({summary.unpriced} unpriced call(s))")
    else:
        _emit(f"Total INR      : {summary.total_inr:.6f}")

    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Extract downloaded deeds with Gemini Batch API"
    )
    parser.add_argument("--input", default=str(processor.DOWNLOADS_DIR))
    parser.add_argument("--model", default=processor.DEFAULT_MODEL)
    parser.add_argument(
        "--limit", type=int, default=10,
        help="Maximum unprocessed PDFs to submit (default: 10)",
    )
    parser.add_argument("--poll-seconds", type=int, default=POLL_SECONDS)
    parser.add_argument(
        "--job",
        help="Retrieve and process an existing Batch job instead of submitting a new one",
    )
    parser.add_argument(
        "--explicit-cache",
        action="store_true",
        default=True,
        help="Mandatory: explicit prompt cache is always enabled for all Batch runs",
    )
    parser.add_argument(
        "--no-explicit-cache",
        action="store_true",
        default=False,
        help="Disallowed: explicit prompt cache is mandatory for all Batch runs",
    )
    parser.add_argument(
        "--cache-ttl",
        default=DEFAULT_CACHE_TTL,
        help=f"TTL for explicit prompt cache (default: {DEFAULT_CACHE_TTL})",
    )
    parser.add_argument(
        "--keep-cache",
        action="store_true",
        help="Do not delete the explicit prompt cache after the Batch job completes",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=None,
        help=f"PDFs per Batch API chunk job (default: BATCH_CHUNK_SIZE or {DEFAULT_CHUNK_SIZE})",
    )
    args = parser.parse_args(argv)
    if args.no_explicit_cache:
        raise SystemExit(
            "Error: --no-explicit-cache is not allowed because explicit prompt caching is mandatory."
        )

    if args.limit < 1:
        raise ValueError("--limit must be at least 1")
    if args.chunk_size is not None and args.chunk_size < 1:
        raise ValueError("--chunk-size must be at least 1")
    pdfs = list_pdfs(args.input, args.limit)
    if not pdfs:
        print("No unprocessed PDFs found.")
        return

    summary = run_batch_extraction(
        pdfs=pdfs,
        model=args.model,
        explicit_cache=True,
        cache_ttl=args.cache_ttl,
        keep_cache=args.keep_cache,
        poll_seconds=args.poll_seconds,
        resume_job=args.job,
        chunk_size=args.chunk_size,
    )
    if summary.failed_pdfs:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
