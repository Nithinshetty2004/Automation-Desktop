# Automation

Windows desktop application controlling the Bihar e-Nibandhan deed-processing automation workflow.

## Project Structure

- `app/` — Desktop GUI (`app/ui/`), core services (`app/core/`), and worker entry points (`app/workers/`, `app/main.py`).
- `automation_engine/` — Playwright browser automation, login/CAPTCHA OCR, form filling, Excel helpers (`automation_engine/excel/`), and PDF cropping/Gemini extraction (`automation_engine/pdf/`).
- `resources/` — Bundled static resources (`prompt.txt`, `icons/`).
- `config/` — Default non-secret configuration template (`.env.example`) and update source metadata (`update_config.json`).
- `docs/` — Release & update workflow documentation (`RELEASE_PROCESS.md`).
- `installer/` — Inno Setup script (`Automation.iss`).
- `.github/workflows/` — Automated Windows Nuitka + Inno Setup release workflow (`build-release.yml`).
- `scripts/` — Nuitka & installer build scripts and import checks.
- `tools/` — Developer utilities (`keygen.py`) and notes.
- `tests/` — Organized into `unit/`, `integration/`, and `regression/` suites.
- `data/` — Local development runtime data (excluded from source control and production builds).

## Development Setup

```powershell
# Run full test suite
.\DA\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v

# Verify imports
.\DA\Scripts\python.exe scripts\check_imports.py

# Launch desktop app in dev mode (uses ./data/ by default)
.\DA\Scripts\python.exe app_main.py
```

## Master Access & Workspace Explorer

The Master Access Key unlocks protected application features and the **Explorer** page. Explorer is rooted at the repository directory in development and the selected runtime-data directory in a compiled build, so it shows project folders or user data rather than packaged DLLs. It supports browsing, opening files with their default app, creating, copying, moving, renaming, and sending selected items to the Windows Recycle Bin after confirmation.

Explorer access is confined to that configured root, rejects symlink/junction paths, and follows the current Windows account's permissions. It does not grant access to arbitrary folders elsewhere on the PC or bypass Windows access controls.

## Production Build & Installer

```powershell
# Run scripts\check_imports.py, build dist\Automation, then create the Inno installer in release\
.\scripts\build.bat
```

Production installations place binaries in the folder selected by the user. Runtime data is stored in that installation folder's `data\` directory by default, including `.env`, workbooks, downloads, logs, backups, and update staging. In Settings, users can instead select the default `%LocalAppData%\Automation\data\` location; existing data is copied and the original is kept as a backup.

For individual test, build, and installer commands, see [commands.txt](./commands.txt).
# Automation-Desktop
# Automation-Desktop
