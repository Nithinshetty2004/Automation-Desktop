import sys

from PySide6.QtCore import QLockFile
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from ..core.controller import Controller
from ..core.data_location import DataLocationService
from ..core.paths import APP_NAME, Paths, asset
from ..core.version import ensure_data_schema_compatible, load_version_info
from .main_window import MainWindow
from .theme import STYLESHEET


def run_app():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    try:
        data_location_service = DataLocationService()
        data_location_service.initialize()
        if data_location_service.last_migration_result.preserved_conflicts:
            QMessageBox.information(
                None,
                APP_NAME,
                f"{data_location_service.last_migration_result.preserved_conflicts} conflicting data file(s) "
                "were saved under migration-backups in the selected data folder.",
            )
        paths = Paths()
        paths.ensure_runtime_dirs()
        paths.seed_env_if_missing()
        ver_info = load_version_info(home=paths.home)
        ensure_data_schema_compatible(paths.home, paths.backups_dir)
    except (OSError, ValueError, RuntimeError) as exc:
        QMessageBox.critical(
            None,
            APP_NAME,
            f"Automation could not prepare its data folder:\n\n{exc}",
        )
        return 1

    app.setApplicationVersion(ver_info.version)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
    icon = asset("icon.png")
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))

    lock = QLockFile(str(paths.control_dir / "app.lock"))
    lock.setStaleLockTime(0)  # only a dead owner process makes the lock stale
    if not lock.tryLock(200):
        QMessageBox.information(None, APP_NAME, "Automation is already open on this PC.")
        return 0

    window = MainWindow(Controller(paths))
    window.show()
    code = app.exec()
    lock.unlock()
    return code
