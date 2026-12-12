# Changelog

## [Unreleased]

### Runtime Data & Notifications
- Packaged builds now keep runtime files and update staging under the selected data folder (`<install folder>\data` by default, or `%LocalAppData%\Automation\data`); switching folders copies files and preserves conflicts/backups without overwriting existing files.
- The Master-gated Explorer opens at the repository in development and the selected runtime-data folder in packaged builds, avoiding the installed DLL directory.
- The notification center displays individual cards with read/unread state and a Mark as read action; the top-bar count shows unread notifications.

## [1.0.4] - 2026-12-12

### Fixed — Batch Execution Local PDF Reuse & Stage 2 Skip
- Scan `downloads/` immediately after the Search Index deed list loads for the active `(office, year, volume, book)`, matching `deed_<no>_<year>_vol<vol_id>/<vol_id>_<no>_<year>.pdf` using deed number and volume year even when `meta.json` is absent or the portal `vol_id` differs from worklist `volume_no`, verifying `%PDF` header and non-empty size.
- Treat `target_deeds` as total (`reused + newly downloaded`): reuse local unsubmitted PDFs first and download only the remaining deficit (`0` portal downloads if `target_deeds` already exists locally).
- Validate sibling `<stem>_extracted.json` files and exclude already-extracted deeds from Gemini Batch API calls (skipping Stage 2 explicit cache and Batch job creation completely when all queued deeds are extracted), while passing all queued deeds into Stage 3 enrichment and form filling.

### Fixed — Stage 3B Form Filling (DOM Add & HTTP `200 OK` Tab Saves / Submit)
- Verified entered Party and Property inputs beforehand, and switched Party Add (`#createbtn`) and Property Add (`#createpropbtn`) to strict visible DOM row-count and content checks with zero `POST`/`PUT` network waits.
- Enforced `HTTP 200 OK` (`POST`/`PUT`) confirmation across **all 3 tab Save buttons** (`Index Save`, `Party Save`, and `Property Save`), `user/v2/village/listv2`, and Final Submit (`meta-data/v1/request/create`), while preserving Index `400` page-conflict range retry and event-driven District → Registration Office → Circle → Village/Thana selection (verifying Circle display text and hidden ID).

### Fixed — `.env` Editor Integrity & Mouse-Wheel Protection
- Enforced `Qt.FocusPolicy.StrongFocus` and unfocused wheel-event ignoring on `ON_VOLUME_FAILURE` and all `QComboBox` / `QSpinBox` / `QDoubleSpinBox` controls inside the `.env` scroll container so page scrolling never alters settings accidentally.
- Fixed trailing-newline rendering during `.env` saves, added verified-backup cleanup for legacy `SYS-*DEED_NO` corrupted keys, and added `Remove`/`Undo` support for custom `.env` variables.

### Improved — Release History Fallback & Offline Rollback Import
- Added GitHub `releases.atom` fallback discovery when the GitHub Releases API is rate-limited, and added **Import .exe...** in **Updates → Version Rollback and Cleanup** (reading PE `VS_FIXEDFILEINFO` or filename version) so older installers can be imported offline for rollback.

## [1.0.3] - 2026-12-11

### Added — Optional Modern Glass UI Color Themes (Settings)
- Added selectable UI color combinations under **Settings → Appearance → UI color theme**: **Modern Glass Cover (Frosted Slate)**, **Modern Nordic Glass (Emerald Mist)**, and **Modern Porcelain Glass (Warm Ivory)**.
- Preserved **Default Light (Classic)** (`default`) as the untouched default visual style; modern glass presets apply across the entire desktop application only when selected and saved by the user.

### Fixed — In-App Updater & TLS Verification
- Fixed Windows updater helper launch flags (`CREATE_NO_WINDOW` without `DETACHED_PROCESS`), added real 1-second PID wait ticks (`ping -n 2 127.0.0.1`), 2-second handle-release settle, `start /wait ""` Inno Setup execution with `/FORCECLOSEAPPLICATIONS`, `apply_update.log` diagnostics, and `QApplication.quit()` on restart.
- Automatically delete the newly downloaded setup `.exe` once post-update startup confirms the upgrade succeeded (while preserving rollback copies and user `data/`).
- Configured HTTPS update manifest/release checks and installer downloads to use an OS + `certifi` CA SSL context and bundled `certifi` package data in Nuitka standalone builds to prevent `SSL: CERTIFICATE_VERIFY_FAILED` on target Windows computers.

## [1.0.2] - 2026-12-11

### Added — Batch Execution Mode (Automation Tab)
- Added a 3-stage **Batch Execution** pipeline (Stage 1: PDF-only download → Stage 2: Gemini Batch API extraction → Stage 3: Thana lookup, page assignment, and portal form filling), leaving the existing Normal Worklist synchronous flow untouched.
- Supports optional deed count override in the UI (defaults to all configured `.env` volumes when unset).

### Added — Chunked Parallel Gemini Batch API & Explicit Prompt Caching
- Mandatory explicit prompt caching (`TTL = 86400s`) with Batch-tier pricing, usage CSV telemetry (`_batch`), and USD/INR cost reporting.
- Configurable `BATCH_CHUNK_SIZE` (default `50`): splits large runs into parallel Batch API chunks sharing a **single** explicit prompt cache, deleted only once after all chunks complete.
- Added transient network retry logic (up to 2 retries with backoff) on file upload, batch job creation, and polling.
- Added detailed step-by-step progress logging for JSONL size, upload timing, poll counts/elapsed time/request progress, and result downloads.

### Changed — Worklist Sorting & `ONLY_YEAR` Filtering (`worklist.py`)
- Sorted volumes by **Volume Year descending**, then **Volume Number ascending** within each year.
- Added `ONLY_YEAR` `.env` support for exact `(volume, year)` matching, with automatic fallback to the next descending year if a volume is not present on the portal.

### Changed — Navigation & Page Number Assignment
- Switched Stage 1 post-download and failed-deed recovery to Chrome's native Back (`page.go_back()`) for near-instant return to Search Index.
- Replaced Gemini-extracted page numbers with sequential PDF-page-count assignment per `(volume, year)` and random fallback below the portal's page limit on conflict.

### Improved — Recovery, Reuse & Session Handling
- Re-runs now prioritize and reuse previously downloaded, unsubmitted local PDFs first and skip Stage 2 re-extraction when `<stem>_extracted.json` already exists.
- Faster mid-run session logout detection, in-memory CAPTCHA OCR model caching for faster re-login, and exact `(office, year, volume, book, deed)` resume without restarting from the top of the worklist.
- Replaced fixed form-filling sleeps across Index, Party, Property, and Submit with event-driven Playwright waits (`page.expect_response` HTTP `200 OK` confirmation on Index save, Party/Property row adds, `user/v2/village/listv2`, and `meta-data/v1/request/create`) while preserving DOM/input verification.
- Eliminated the Stage 3B initial volume reopen by using a 4-step Search Index fallback chain (`already on Search Index` → Chrome native Back → portal Back button → last-resort volume reopen).

## [1.0.1] - 2026-12-09

### Fixes
- Retry rejected page-number ranges by reopening the Index tab before refilling.
## [1.0.0] - 2026-12-08 (Phase 4 / D4 Production Release)

### Architecture & Packaging
- Reorganized project into clean packages: `app/`, `automation_engine/`, `resources/`, `config/`, `scripts/`, `installer/`, `tools/`, and `tests/{unit,integration,regression}/`.
- Consolidated desktop, worker (`--worker`), and deed extractor (`--processor`) under canonical entry point `app/main.py`.
- Separated runtime data from installation files: production installs default user data to `%LocalAppData%\Automation\data\`.
- Bundled application, PySide6 plugins, Playwright Node driver, `ddddocr` ONNX models, `resources/prompt.txt`, and `config/.env.example` into self-contained Nuitka standalone output (`Automation.exe`) with zero Python requirement on end-user PCs.
- Added Inno Setup per-user installer (`installer/Automation.iss`) preserving user `.env`, Excel inputs, downloads, returned data, Chrome profile, backups, logs, and access files across upgrades and uninstalls.
- Added version metadata (`VERSION`, `app/core/version.py`) and safe reversible data-schema migration hooks.
- Added `GEMINI_API_KEY` System/Master Access Lock protection in EnvService and EnvTab (masked by default, first-time entry allowed without unlock, System/Master key required to reveal, copy, edit, or clear existing keys, immediate re-masking on manual lock/timeout/close, log/preview/error redaction, preserved during unrelated `.env` saves).
- Added Centralized GitHub Update System (`app/core/version_service.py`, `update_manifest.py`, `update_downloader.py`, `update_verifier.py`, `update_installer.py`, `update_service.py`, `app/ui/updates_tab.py`, Dashboard update banner, About dialog, `config/update_config.json`, `scripts/build_helpers/generate_release_manifest.py`, and `.github/workflows/build-release.yml`) with SHA-256 + PE + Authenticode verification, `%LocalAppData%\Automation\updates\` staging, graceful worker stop before unattended upgrade, rollback preservation, and post-update startup verification.

### Preserved D1 / D2 / D3 Features
- D1: Dashboard, Terminal, Controller lifecycle, Graceful Stop, Force Stop, Worker Reattachment, Manual Submission handling.
- D2: Env Editor, `SYSTEM_ID` Admin/Master lock with 5-minute idle timeout, Excel validation/upload, backups, Safe Restart, Chrome lifecycle handling, Rollback.
- D3: Deeds tab (`processing_report.csv`), Downloads tab with System/Master Recycle Bin deletion, Centralized JSONL logging + CSV/JSONL export, 96-hour LogRetentionService, 60-minute CropsCleanupService, and `DEED_NO` / `CONTINUE_AFTER_DEED` specific-deed mode.

