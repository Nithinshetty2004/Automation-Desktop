"""Verify all package modules import cleanly after restructuring."""
import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MODULES = [
    "app.main",
    "app.core.access",
    "app.core.access_data",
    "app.core.applog",
    "app.core.controller",
    "app.core.crops_cleanup",
    "app.core.deed_lookup",
    "app.core.deeds_service",
    "app.core.downloads_service",
    "app.core.env_service",
    "app.core.excel_service",
    "app.core.files",
    "app.core.filesystem",
    "app.core.log_export",
    "app.core.log_retention",
    "app.core.paths",
    "app.core.preferences",
    "app.core.runstatus",
    "app.core.safe_restart",
    "app.core.update_downloader",
    "app.core.update_installer",
    "app.core.update_manifest",
    "app.core.update_service",
    "app.core.update_verifier",
    "app.core.version",
    "app.core.version_service",
    "app.core.workspace_files_service",
    "app.core.system_info",
    "app.ui.app",
    "app.ui.main_window",
    "app.ui.components",
    "app.ui.deeds_tab",
    "app.ui.downloads_tab",
    "app.ui.env_tab",
    "app.ui.files_tab",
    "app.ui.logs_tab",
    "app.ui.updates_tab",
    "app.ui.pages.automation_page",
    "app.ui.pages.deeds_page",
    "app.ui.pages.downloads_page",
    "app.ui.pages.environment_page",
    "app.ui.pages.explorer_page",
    "app.ui.pages.files_page",
    "app.ui.pages.logs_page",
    "app.ui.pages.overview_page",
    "app.ui.pages.security_page",
    "app.ui.pages.settings_page",
    "app.ui.pages.terminal_page",
    "app.ui.pages.updates_page",
    "app.ui.theme",
    "app.ui.dialogs.deed_logs_dialog",
    "app.workers.worker",
    "app.workers.batch_worker",
    "app.workers.processor",
    "automation_engine.batch_extract",
    "automation_engine.batch_runner",
    "automation_engine.session",
    "automation_engine.state",
    "automation_engine.control",
    "automation_engine.util",
    "automation_engine.extract",
    "automation_engine.forms",
    "automation_engine.fill",
    "automation_engine.navigation",
    "automation_engine.returned",
    "automation_engine.excel.worklist",
    "automation_engine.excel.thana",
    "automation_engine.pdf.fix_pdf_bytes",
    "automation_engine.pdf.deed_crop_and_enhance",
    "automation_engine.pdf.data_processor",
]


def main() -> int:
    for mod in MODULES:
        importlib.import_module(mod)
    print(f"Verified {len(MODULES)} module imports cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
