import sys

from PySide6.QtCore import QLockFile
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from ..core.controller import Controller
from ..core.paths import APP_NAME, Paths, asset
from .main_window import MainWindow
from .theme import STYLESHEET


def run_app():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
    icon = asset("icon.png")
    if icon.exists():
        app.setWindowIcon(QIcon(str(icon)))

    paths = Paths()
    paths.control_dir.mkdir(parents=True, exist_ok=True)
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
