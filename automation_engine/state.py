import csv
import json
import os
import random
import re
import time
from collections import Counter
from pathlib import Path

from app.core.paths import home_dir
from .util import log

MAX_DEED_ATTEMPTS = int(os.getenv("MAX_DEED_ATTEMPTS", "3"))
RETRY_NEEDS_REVIEW = os.getenv("RETRY_NEEDS_REVIEW", "false").strip().lower() == "true"
PORTAL_MAX_PAGE_LIMIT = 999

VOLUME_STATUSES = {"in_progress", "completed", "needs_review", "paused"}
DONE_DEED_STATUSES = {"submitted", "done", "completed", "saved"}
REPORT_COLUMNS = ["record_type", "volume_signature", "deed_no", "status", "detail", "updated_at"]


def volume_signature(office, year, volume, book):
    """office|year|volume|book, lowercased, trailing '(4700)' code removed."""
    office = re.sub(r"\s*\(\d+\)\s*$", "", str(office or ""))
    office = re.sub(r"\s+", " ", office).strip().casefold()
    return "|".join([office, str(year).strip(), str(volume).strip(), str(book).strip()])


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class State:
    """Remembers which deeds and volumes were handled so the loop never repeats one."""

    def __init__(self, path, report_path=None):
        self.path = Path(path)
        self.report_path = (
            Path(report_path)
            if report_path
            else (home_dir() / "returned_data" / "processing_report.csv")
        )
        self.data = {"deeds": {}, "volumes": {}, "volumes_done": []}
        self.data.update(self._load())
        for key in ("deeds", "volumes", "pages", "random_pages"):
            if not isinstance(self.data.get(key), dict):
                self.data[key] = {}
        if not isinstance(self.data.get("volumes_done"), list):
            self.data["volumes_done"] = []
        self._attempted = set()
        self._deferred_extraction_failed: list[str] = []
        self._final_pass_tried: set[str] = set()

    def _load(self):
        """Saved state, or {} when the file is missing or empty. An unreadable file is set aside and ignored."""
        if not self.path.exists():
            return {}
        text = self.path.read_text(encoding="utf-8-sig")
        if not text.strip():
            log(f"{self.path.name} is empty: starting with a fresh state")
            return {}
        try:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            pass
        aside = self.path.with_name(f"{self.path.stem}.corrupt_{time.strftime('%Y%m%d_%H%M%S')}{self.path.suffix}")
        os.replace(self.path, aside)
        log(f"{self.path.name} could not be read. Kept as {aside.name}; starting with a fresh state")
        return {}

    # ---- deeds -------------------------------------------------------
    @staticmethod
    def _key(sig, deed_no):
        return f"{sig}#{deed_no}"

    def tried(self, sig, deed_no):
        """True only for a repeat within this run, a finished deed, or too many attempts."""
        key = self._key(sig, deed_no)
        if key in self._attempted:
            return True
        entry = self.data["deeds"].get(key)
        if not entry:
            return False
        if entry["status"] in DONE_DEED_STATUSES:
            return True
        return entry.get("attempts", 0) >= MAX_DEED_ATTEMPTS

    def mark(self, sig, deed_no, status, detail=None):
        key = self._key(sig, deed_no)
        self._attempted.add(key)
        old = self.data["deeds"].get(key, {})
        attempts = old.get("attempts", 0) + (1 if status == "in_progress" else 0)
        self.data["deeds"][key] = {
            "status": status,
            "detail": detail,
            "attempts": attempts,
            "at": _now(),
        }
        self._save()

    def is_extraction_failed(self, sig, deed_no):
        """True when the deed's last recorded status is extraction_failed."""
        entry = self.data["deeds"].get(self._key(sig, deed_no))
        return bool(isinstance(entry, dict) and entry.get("status") == "extraction_failed")

    def mark_extraction_failed(self, sig, deed_no, detail=None):
        """Mark an extraction failure on a downloaded PDF and queue it to process at last (once per run)."""
        key = self._key(sig, deed_no)
        self.mark(sig, deed_no, "extraction_failed", detail)
        if key not in self._final_pass_tried and key not in self._deferred_extraction_failed:
            self._deferred_extraction_failed.append(key)

    def has_deferred_extraction_failed(self, sig):
        prefix = f"{sig}#"
        return any(k.startswith(prefix) for k in self._deferred_extraction_failed)

    def release_deferred_extraction_failed(self, sig):
        """Release deferred extraction_failed deeds for `sig` so they can be processed last once."""
        prefix = f"{sig}#"
        released = []
        remaining = []
        for key in self._deferred_extraction_failed:
            if key.startswith(prefix):
                entry = self.data["deeds"].get(key, {})
                if entry.get("attempts", 0) < MAX_DEED_ATTEMPTS:
                    self._attempted.discard(key)
                    self._final_pass_tried.add(key)
                    released.append(key.partition("#")[2])
            else:
                remaining.append(key)
        self._deferred_extraction_failed = remaining
        return released

    def release_in_progress(self):
        """After a session loss: flag interrupted deeds and let them be retried in this run."""
        for key, entry in self.data["deeds"].items():
            if entry["status"] == "in_progress":
                entry["status"] = "interrupted_needs_check"
                entry["at"] = _now()
                self._attempted.discard(key)
        self._save()

    # ---- volumes -----------------------------------------------------
    def mark_volume(self, sig, status, detail=None):
        if status not in VOLUME_STATUSES:
            raise ValueError(f"Unknown volume status: {status}")
        self.data["volumes"][sig] = {"status": status, "detail": detail, "at": _now()}
        self._save()

    def volume_status(self, sig):
        return self.data["volumes"].get(sig, {}).get("status")

    def should_skip_volume(self, sig):
        status = self.volume_status(sig)
        if status == "completed":
            return True
        if status == "needs_review":
            return not RETRY_NEEDS_REVIEW
        return False

    def mark_volume_done(self, sig):
        self.mark_volume(sig, "completed")

    def done_volumes(self):
        done = {s for s, v in self.data["volumes"].items() if v["status"] == "completed"}
        return done | set(self.data["volumes_done"])

    @staticmethod
    def _valid_ranges(mapping: dict, exclude=None) -> list[tuple[int, int]]:
        ranges = []
        for deed, pair in mapping.items():
            if exclude is not None and deed == str(exclude):
                continue
            try:
                start, end = int(pair[0]), int(pair[1])
            except (TypeError, ValueError, IndexError):
                continue
            if 1 <= start <= PORTAL_MAX_PAGE_LIMIT and 1 <= end <= PORTAL_MAX_PAGE_LIMIT:
                ranges.append((start, end))
        return ranges

    def used_page_ranges(self, sig, exclude=None):
        seq_ranges = self._valid_ranges(self.data["pages"].get(sig, {}), exclude=exclude)
        rand_ranges = self._valid_ranges(self.data["random_pages"].get(sig, {}), exclude=exclude)
        return seq_ranges + rand_ranges

    def _pick_random_range(self, sig, deed, span: int, used: list[tuple[int, int]]) -> tuple[int, int]:
        span_int = max(1, int(span))
        max_start = PORTAL_MAX_PAGE_LIMIT - span_int + 1
        if max_start < 1:
            raise ValueError(
                f"PDF page count {span_int} exceeds portal limit 1-{PORTAL_MAX_PAGE_LIMIT}"
            )
        candidates = [
            s
            for s in range(1, max_start + 1)
            if not any(s <= b and a <= (s + span_int - 1) for a, b in used)
        ]
        if not candidates:
            rejected_starts = {
                int(pair[0])
                for store in (self.data.get("pages", {}).get(sig, {}), self.data.get("random_pages", {}).get(sig, {}))
                for k, pair in store.items()
                if ":rejected:" in str(k)
            }
            candidates = [s for s in range(1, max_start + 1) if s not in rejected_starts] or list(
                range(1, max_start + 1)
            )
        start = random.choice(candidates)
        end = start + span_int - 1
        self.data["pages"].setdefault(sig, {}).pop(str(deed), None)
        self.data["random_pages"].setdefault(sig, {})[str(deed)] = [start, end]
        self._save()
        return start, end

    def assign_sequential_pages(self, sig, deed, span: int) -> tuple[int, int, str | None]:
        """Assign the next sequential range [start, end] from PDF page count, with random fallback."""
        span_int = max(1, int(span))
        seq_used = self._valid_ranges(self.data["pages"].get(sig, {}), exclude=deed)
        all_used = self.used_page_ranges(sig, exclude=deed)
        start = max((end for _, end in seq_used), default=0) + 1
        while True:
            end = start + span_int - 1
            overlapping_ends = [b for a, b in all_used if start <= b and a <= end]
            if not overlapping_ends:
                break
            start = max(overlapping_ends) + 1

        if start + span_int - 1 <= PORTAL_MAX_PAGE_LIMIT:
            end = start + span_int - 1
            self.data["random_pages"].setdefault(sig, {}).pop(str(deed), None)
            self.data["pages"].setdefault(sig, {})[str(deed)] = [start, end]
            self._save()
            note = (
                f"pages assigned sequentially {start}-{end} from {span_int} PDF page(s)"
                if all_used
                else None
            )
            return start, end, note

        start, end = self._pick_random_range(sig, deed, span_int, all_used)
        return (
            start,
            end,
            f"sequential range exceeded portal limit {PORTAL_MAX_PAGE_LIMIT}; picked random {start}-{end}",
        )

    def set_pages(self, sig, deed, start, end):
        self.data["random_pages"].setdefault(sig, {}).pop(str(deed), None)
        self.data["pages"].setdefault(sig, {})[str(deed)] = [int(start), int(end)]
        self._save()

    def shift_pages(self, sig, deed, rejected_from, rejected_to, span):
        """Portal rejected this range. Mark it used and pick a random unused range <= PORTAL_MAX_PAGE_LIMIT."""
        pages = self.data["pages"].setdefault(sig, {})
        random_pages = self.data["random_pages"].setdefault(sig, {})
        was_random = str(deed) in random_pages
        pages.pop(str(deed), None)
        random_pages.pop(str(deed), None)
        rej_key = f"{deed}:rejected:{rejected_from}-{rejected_to}"
        target_store = random_pages if was_random else pages
        target_store[rej_key] = [int(rejected_from), int(rejected_to)]
        used = self.used_page_ranges(sig, exclude=deed)
        return self._pick_random_range(sig, deed, span, used)

    # ---- reporting / saving -----------------------------------------
    def summary(self):
        deeds = Counter(e["status"] for e in self.data["deeds"].values())
        vols = Counter(v["status"] for v in self.data["volumes"].values())
        fmt = lambda c: ", ".join(f"{k}={v}" for k, v in sorted(c.items())) or "none"
        return f"Deed outcomes: {fmt(deeds)} | Volume outcomes: {fmt(vols)}"

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        self._write_report()

    def _write_report(self):
        rows = []
        for sig, v in self.data["volumes"].items():
            rows.append(["volume", sig, "", v["status"], v.get("detail") or "", v["at"]])
        for key, e in self.data["deeds"].items():
            sig, _, deed_no = key.rpartition("#")
            rows.append(["deed", sig, deed_no, e["status"], e.get("detail") or "", e.get("at", "")])
        try:
            self.report_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.report_path.with_suffix(".tmp")
            with tmp.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(REPORT_COLUMNS)
                writer.writerows(rows)
            os.replace(tmp, self.report_path)
        except OSError as exc:
            log(f"WARNING: could not write {self.report_path} (open in Excel?): {exc}")