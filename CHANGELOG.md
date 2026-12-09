# Changelog

## [Unreleased]

### Runtime Data & Notifications
- Packaged builds now keep runtime files and update staging under the selected data folder (`<install folder>\data` by default, or `%LocalAppData%\Automation\data`); switching folders copies files and preserves conflicts/backups without overwriting existing files.
- The Master-gated Explorer opens at the repository in development and the selected runtime-data folder in packaged builds, avoiding the installed DLL directory.
- The notification center displays individual cards with read/unread state and a Mark as read action; the top-bar count shows unread notifications.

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

