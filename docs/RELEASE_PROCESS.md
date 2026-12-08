# Automation Release & Update Guide

## 1. Repository Setup

Keep the application source code in a **private GitHub repository** without committing any runtime user data, credentials, `.env` files, `worklist.xlsx`, `THANA_NO.xlsx`, Chrome profiles, downloads, logs, or virtual environments (`.gitignore` excludes all of them).

### Release Asset Options (Zero Embedded Tokens)

The desktop executable never contains GitHub Personal Access Tokens, developer credentials, or GitHub Actions secrets. Choose one supported distribution pattern:

1. **Separate Public Release Repo + Private Source Repo**:
   - Keep code in your private source repo.
   - Publish compiled `Automation-Setup.exe`, `latest.json`, `SHA256SUMS.txt`, and `CHANGELOG.md` to a public releases-only repo (configured via repository variable `RELEASE_REPO=OWNER/PUBLIC-RELEASES-REPO`).
2. **Backend-Mediated Authenticated Download Service**:
   - Host `latest.json` and signed installer downloads behind your internal API endpoint and pass short-lived session auth headers dynamically via `UpdateService(auth_header_provider=...)`.

## 2. GitHub Repository Variables & Secrets

Optional **Variables** (`Settings -> Secrets and variables -> Actions -> Variables`):
- `RELEASE_REPO` — Target `OWNER/REPO` embedded into `config/update_config.json` (defaults to `${{ github.repository }}`).
- `EXPECTED_PUBLISHER` — Subject substring verified via Authenticode when signing is enabled (e.g., `CN=YourCompany`).
- `REQUIRE_SIGNATURE` — `true` or `false` (default `false`).
- `CODESIGN_TIMESTAMP_URL` — Authenticode RFC 3161 timestamp server URL (default `http://timestamp.digicert.com`).

Optional **Secrets** (`Settings -> Secrets and variables -> Actions -> Secrets`):
- `CODESIGN_PFX_BASE64` — Base64-encoded `.pfx` code-signing certificate for `Automation.exe` and `Automation-Setup.exe`.
- `CODESIGN_PFX_PASSWORD` — Certificate password.

## 3. Versioning & Publishing a Release

1. Update `VERSION` (semantic versioning: `MAJOR.MINOR.PATCH`) and add release notes under `## [X.Y.Z]` in `CHANGELOG.md`.
2. Commit and push to `main`:
   ```bash
   git add .
   git commit -m "Release v1.1.0"
   git push origin main
   ```
3. Push a matching version tag:
   ```bash
   git tag v1.1.0
   git push origin v1.1.0
   ```

GitHub Actions (`.github/workflows/build-release.yml`) automatically runs on `windows-latest`:
1. Validates that tag `vX.Y.Z` matches `VERSION`.
2. Runs import checks (`scripts/check_imports.py`) and the full test suite (`tests/`). Stops if any test fails.
3. Compiles `Automation.exe` in Nuitka standalone mode (`scripts/build_helpers/build_nuitka.py`).
4. Builds `Automation-Setup.exe` with Inno Setup (`scripts/build_helpers/build_installer.py`).
5. Generates `latest.json`, `SHA256SUMS.txt`, and `CHANGELOG.md` (`scripts/build_helpers/generate_release_manifest.py`).
6. Publishes the installer and metadata cleanly to GitHub Releases without loose `.py` files.

## 4. End-User Update & Rollback Behavior

- Target Windows computers require **zero** Python, pip, Git, Nuitka, or build tools.
- Installers stage under the selected data root (`<install folder>\data\updates\` by default, or `%LocalAppData%\Automation\data\updates\` when the default data folder is selected), verify SHA-256 + Windows PE headers (+ Authenticode signature when configured), wait for running automation workers to stop gracefully (never force-killing Chrome or interrupting pending manual submissions), run `Automation-Setup.exe /SILENT /CLOSEAPPLICATIONS /NORESTART`, relaunch the updated app, and preserve runtime data in the selected folder.
- A copy of the prior installer is retained in the selected data root's `updates\previous\` folder for manual rollback if needed.
