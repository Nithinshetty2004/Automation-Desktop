from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from ..core.controller import RunState
from ..core.paths import APP_NAME
from ..core.update_downloader import DownloadProgress
from ..core.update_service import UpdateService, UpdateState, UpdateStatus

SB = QMessageBox.StandardButton


def _fmt_size(n: int) -> str:
    if n <= 0:
        return "-"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB ({n:,} bytes)"
    return f"{n / (1024 * 1024):.2f} MB ({n:,} bytes)"


class _CheckWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: UpdateService, force: bool):
        super().__init__()
        self.service = service
        self.force = force

    def run(self) -> None:
        try:
            st = self.service.check_for_updates(force=self.force)
        except Exception as exc:
            st = self.service.status()
            st.state = UpdateState.FAILED
            st.error_message = str(exc)
        self.finished.emit(st)


class _DownloadWorker(QObject):
    progress = Signal(int, int, int)
    finished = Signal(object)

    def __init__(self, service: UpdateService):
        super().__init__()
        self.service = service

    def run(self) -> None:
        try:
            st = self.service.download_and_verify(
                progress_cb=lambda p: self.progress.emit(p.bytes_downloaded, p.total_bytes, p.percent)
            )
        except Exception as exc:
            st = self.service.status()
            st.state = UpdateState.FAILED
            st.error_message = str(exc)
        self.finished.emit(st)


class _InstallWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: UpdateService, wait_timeout_s: float = 60.0):
        super().__init__()
        self.service = service
        self.wait_timeout_s = wait_timeout_s

    def run(self) -> None:
        try:
            st = self.service.install_and_restart(wait_timeout_s=self.wait_timeout_s)
        except Exception as exc:
            st = self.service.status()
            st.state = UpdateState.FAILED
            st.error_message = str(exc)
        self.finished.emit(st)


class _RollbackWorker(QObject):
    progress = Signal(int, int, int)
    finished = Signal(object)

    def __init__(self, service: UpdateService, target_version: str, delete_newer: bool, wait_timeout_s: float = 60.0):
        super().__init__()
        self.service = service
        self.target_version = target_version
        self.delete_newer = delete_newer
        self.wait_timeout_s = wait_timeout_s

    def run(self) -> None:
        try:
            st = self.service.rollback_and_restart(
                target_version=self.target_version,
                delete_newer=self.delete_newer,
                progress_cb=lambda p: self.progress.emit(p.bytes_downloaded, p.total_bytes, p.percent),
                wait_timeout_s=self.wait_timeout_s,
            )
        except Exception as exc:
            st = self.service.status()
            st.state = UpdateState.FAILED
            st.error_message = str(exc)
        self.finished.emit(st)


class ReleaseNotesDialog(QDialog):
    def __init__(self, version: str, release_date: str, notes: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} - Release Notes ({version or 'Latest'})")
        self.resize(560, 380)
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.addWidget(
            QLabel(
                f"<b>Version:</b> {version or '-'} &nbsp;|&nbsp; <b>Release Date:</b> {release_date or '-'}"
            )
        )
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(notes or "No release notes provided for this version.")
        root.addWidget(view, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        btn = QPushButton("Close")
        btn.clicked.connect(self.accept)
        row.addWidget(btn)
        root.addLayout(row)


class UpdatesTab(QWidget):
    """Centralized GitHub Releases / backend update manager tab."""

    def __init__(self, update_service: UpdateService, on_request_app_close=None, on_status_changed=None):
        super().__init__()
        self.update_service = update_service
        self.on_request_app_close = on_request_app_close
        self.on_status_changed = on_status_changed
        self._busy = False
        self._threads: list[tuple[QThread, QObject]] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(14)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        card = QFrame(objectName="card")
        card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(10)

        head = QHBoxLayout()
        head_txt = QVBoxLayout()
        head_txt.setSpacing(2)
        head_txt.addWidget(QLabel("Application Updates", objectName="section_title"))
        head_txt.addWidget(
            QLabel(
                "Checks releases from the configured update manifest, verifies SHA-256 and executable integrity, "
                "and preserves all user data in data/.",
                objectName="muted",
            )
        )
        head.addLayout(head_txt, 1)

        self.chk_auto = QCheckBox("Auto-check every 24h")
        head.addWidget(self.chk_auto)
        card_layout.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(8)
        self.fields: dict[str, QLabel] = {}
        rows = [
            ("installed", "Installed version"),
            ("latest", "Latest available version"),
            ("status", "Update status"),
            ("date", "Release date"),
            ("size", "Downloaded installer size"),
            ("verified", "Verification status"),
            ("last_check", "Last check time"),
            ("last_result", "Last update result"),
        ]
        for idx, (key, label_text) in enumerate(rows):
            k = QLabel(label_text, objectName="key")
            v = QLabel("-", objectName="value")
            v.setWordWrap(True)
            v.setMinimumHeight(20)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(k, idx, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, idx, 1)
            self.fields[key] = v

        sel_row_idx = len(rows)
        grid.addWidget(QLabel("Target update version", objectName="key"), sel_row_idx, 0, Qt.AlignmentFlag.AlignVCenter)
        self.cmb_target_version = QComboBox()
        self.cmb_target_version.setMinimumWidth(240)
        self.cmb_target_version.setMinimumHeight(30)
        self.cmb_target_version.setEnabled(False)
        grid.addWidget(self.cmb_target_version, sel_row_idx, 1, Qt.AlignmentFlag.AlignLeft)
        grid.setColumnStretch(1, 1)
        card_layout.addLayout(grid)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        card_layout.addWidget(self.progress_bar)

        self.error_lbl = QLabel("", objectName="error")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.hide()
        card_layout.addWidget(self.error_lbl)

        btn_row = QHBoxLayout()
        self.btn_check = QPushButton("Check for Updates", objectName="primary")
        self.btn_download = QPushButton("Download Update", objectName="accent")
        self.btn_install = QPushButton("Install Update")
        self.btn_restart_update = QPushButton("Restart and Update", objectName="primary")
        self.btn_notes = QPushButton("View Release Notes")
        for b in (
            self.btn_check,
            self.btn_download,
            self.btn_install,
            self.btn_restart_update,
            self.btn_notes,
        ):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        card_layout.addLayout(btn_row)
        root.addWidget(card)

        rollback_card = QFrame(objectName="card")
        rollback_card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        rb_layout = QVBoxLayout(rollback_card)
        rb_layout.setContentsMargins(18, 14, 18, 14)
        rb_layout.setSpacing(8)
        rb_layout.addWidget(QLabel("Version Rollback and Cleanup", objectName="section_title"))
        rb_layout.addWidget(
            QLabel(
                "Switch back to the previous or an older available release while keeping all data in data/ intact, "
                "and optionally delete newer downloaded update files.",
                objectName="muted",
            )
        )
        rb_controls = QHBoxLayout()
        rb_controls.setSpacing(10)
        rb_controls.addWidget(QLabel("Rollback version:", objectName="key"))
        self.cmb_rollback_version = QComboBox()
        self.cmb_rollback_version.setMinimumWidth(240)
        self.cmb_rollback_version.setMinimumHeight(30)
        rb_controls.addWidget(self.cmb_rollback_version)
        self.chk_delete_newer = QCheckBox("Delete newer downloaded update files")
        self.chk_delete_newer.setChecked(True)
        rb_controls.addWidget(self.chk_delete_newer)
        rb_controls.addStretch(1)
        self.btn_import_rollback = QPushButton("Import .exe...")
        self.btn_import_rollback.setToolTip(
            "Load an older Automation-Setup.exe from disk (for example, extracted from GitHub Actions artifacts)."
        )
        self.btn_delete_newer = QPushButton("Delete Newer Updates")
        self.btn_rollback = QPushButton("Rollback and Restart", objectName="danger")
        rb_controls.addWidget(self.btn_import_rollback)
        rb_controls.addWidget(self.btn_delete_newer)
        rb_controls.addWidget(self.btn_rollback)
        rb_layout.addLayout(rb_controls)
        self.rollback_info_lbl = QLabel("", objectName="muted")
        self.rollback_info_lbl.setWordWrap(True)
        rb_layout.addWidget(self.rollback_info_lbl)
        root.addWidget(rollback_card)

        notes_card = QFrame(objectName="card")
        notes_layout = QVBoxLayout(notes_card)
        notes_layout.setContentsMargins(18, 14, 18, 14)
        notes_layout.setSpacing(6)
        notes_layout.addWidget(QLabel("Release Notes", objectName="section_title"))
        self.notes_view = QPlainTextEdit()
        self.notes_view.setReadOnly(True)
        self.notes_view.setMinimumHeight(140)
        self.notes_view.setPlaceholderText("Release notes appear here after checking for updates.")
        notes_layout.addWidget(self.notes_view, 1)
        root.addWidget(notes_card, 1)

        self.chk_auto.toggled.connect(self.update_service.set_auto_check)
        self.cmb_target_version.currentIndexChanged.connect(self._on_target_version_changed)
        self.cmb_rollback_version.currentIndexChanged.connect(self._on_rollback_version_changed)
        self.btn_check.clicked.connect(lambda: self.check_updates_async(force=True))
        self.btn_download.clicked.connect(self.download_update_async)
        self.btn_install.clicked.connect(self.install_update_clicked)
        self.btn_restart_update.clicked.connect(self.restart_and_update_clicked)
        self.btn_notes.clicked.connect(self._view_release_notes)
        self.btn_import_rollback.clicked.connect(self._import_rollback_exe_clicked)
        self.btn_delete_newer.clicked.connect(self._delete_newer_updates_clicked)
        self.btn_rollback.clicked.connect(self.rollback_and_restart_clicked)

        self.apply_status(self.update_service.status())

    def apply_status(self, st: UpdateStatus) -> None:
        self.chk_auto.blockSignals(True)
        self.chk_auto.setChecked(st.auto_check_enabled)
        self.chk_auto.blockSignals(False)

        self.fields["installed"].setText(st.installed_version or "-")
        self.fields["latest"].setText(st.latest_version or ("-" if st.config_configured else "Not configured"))
        self.fields["status"].setText(st.state.value)
        self.fields["date"].setText(st.release_date or "-")
        self.fields["size"].setText(_fmt_size(st.installer_size_bytes))
        self.fields["verified"].setText(st.verification_status or "-")
        self.fields["last_check"].setText(st.last_check_time or "-")
        self.fields["last_result"].setText(st.last_result or "-")

        if st.release_notes:
            self.notes_view.setPlainText(st.release_notes)

        if st.error_message:
            self.error_lbl.setText(st.error_message)
            self.error_lbl.show()
        else:
            self.error_lbl.hide()

        if st.state == UpdateState.DOWNLOADING:
            self.progress_bar.setValue(st.download_progress)
            self.progress_bar.show()
        elif st.state in (UpdateState.DOWNLOAD_COMPLETE, UpdateState.VERIFYING, UpdateState.READY_TO_INSTALL):
            self.progress_bar.setValue(100)
            self.progress_bar.show()
        else:
            self.progress_bar.hide()

        in_progress = self._busy or st.state in (
            UpdateState.CHECKING,
            UpdateState.DOWNLOADING,
            UpdateState.VERIFYING,
            UpdateState.WAITING_FOR_WORKER,
            UpdateState.INSTALLING,
            UpdateState.RESTARTING,
        )
        can_check = not in_progress
        can_download = (
            not in_progress
            and st.manifest is not None
            and st.state in (UpdateState.UPDATE_AVAILABLE, UpdateState.UPDATE_REQUIRED, UpdateState.FAILED)
        )
        ready_to_install = (
            not in_progress
            and st.state == UpdateState.READY_TO_INSTALL
            and st.installer_path is not None
        )
        has_notes = bool(st.release_notes or st.manifest is not None)

        self.btn_check.setEnabled(can_check)
        self.btn_download.setVisible(can_download or st.state == UpdateState.DOWNLOADING)
        self.btn_download.setEnabled(can_download)
        self.btn_install.setVisible(ready_to_install)
        self.btn_install.setEnabled(ready_to_install)
        self.btn_restart_update.setVisible(ready_to_install)
        self.btn_restart_update.setEnabled(ready_to_install)
        self.btn_notes.setVisible(has_notes)
        self.btn_notes.setEnabled(has_notes)

        # Populate target update versions (newest first, default newest)
        self.cmb_target_version.blockSignals(True)
        self.cmb_target_version.clear()
        releases = st.available_releases or ([st.manifest] if st.manifest else [])
        newest_ver = releases[0].version if releases else ""
        sel_idx = 0
        for i, rel in enumerate(releases):
            tag = f"v{rel.version}"
            tags = []
            if rel.version == newest_ver:
                tags.append("Newest - Default")
            if rel.version == st.installed_version:
                tags.append("Current")
            label = f"{tag} ({', '.join(tags)})" if tags else tag
            self.cmb_target_version.addItem(label, rel.version)
            if rel.version == (st.selected_version or st.latest_version):
                sel_idx = i
        if releases:
            self.cmb_target_version.setCurrentIndex(sel_idx)
        self.cmb_target_version.setEnabled((not in_progress) and len(releases) > 0)
        self.cmb_target_version.blockSignals(False)

        # Populate rollback versions (previous / older versions first)
        self.cmb_rollback_version.blockSignals(True)
        self.cmb_rollback_version.clear()
        rb_vers = list(st.rollback_versions or [])
        local_set = set(st.local_rollback_versions or [])
        rb_idx = 0
        for i, ver in enumerate(rb_vers):
            parts = []
            if i == 0:
                parts.append("Previous - Default")
            parts.append("Cached" if ver in local_set else "Download")
            self.cmb_rollback_version.addItem(f"v{ver} ({', '.join(parts)})", ver)
            if ver == st.selected_rollback_version:
                rb_idx = i
        if rb_vers:
            self.cmb_rollback_version.setCurrentIndex(rb_idx)
        self.cmb_rollback_version.setEnabled((not in_progress) and len(rb_vers) > 0)
        self.cmb_rollback_version.blockSignals(False)

        selected_rb = self.cmb_rollback_version.currentData() or st.installed_version
        newer_cached = self.update_service.newer_cached_installers(str(selected_rb or st.installed_version))
        can_rollback = (not in_progress) and bool(rb_vers)
        self.btn_import_rollback.setEnabled(not in_progress)
        self.btn_rollback.setEnabled(can_rollback)
        self.btn_delete_newer.setEnabled((not in_progress) and bool(self.update_service.newer_cached_installers()))
        if rb_vers:
            cached_txt = (
                f"{len(newer_cached)} newer downloaded installer(s) will be removed on rollback."
                if newer_cached
                else "Older releases are ready for rollback."
            )
            if st.releases_history_warning:
                cached_txt = f"{cached_txt} ({st.releases_history_warning})"
            self.rollback_info_lbl.setText(cached_txt)
        elif st.releases_history_warning:
            self.rollback_info_lbl.setText(
                f"{st.releases_history_warning} Check for updates again or click 'Import .exe...' "
                "to load an older Automation-Setup.exe (for example from GitHub Actions artifacts)."
            )
        else:
            self.rollback_info_lbl.setText(
                "No older GitHub Releases detected yet. Check for updates, or click 'Import .exe...' "
                "to load a local older Automation-Setup.exe (such as a GitHub Actions artifact)."
            )

        if self.on_status_changed:
            self.on_status_changed(st)

    def check_updates_async(self, force: bool = True) -> None:
        if self._busy:
            return
        self._busy = True
        st = self.update_service.status()
        st.state = UpdateState.CHECKING
        self.apply_status(st)

        thread = QThread(self)
        worker = _CheckWorker(self.update_service, force=force)
        worker.moveToThread(thread)
        self._threads.append((thread, worker))
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_worker_finished, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    def download_update_async(self) -> None:
        if self._busy:
            return
        self._busy = True
        st = self.update_service.status()
        st.state = UpdateState.DOWNLOADING
        st.download_progress = 0
        self.apply_status(st)

        thread = QThread(self)
        worker = _DownloadWorker(self.update_service)
        worker.moveToThread(thread)
        self._threads.append((thread, worker))
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_download_progress, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._on_worker_finished, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    def install_update_clicked(self) -> None:
        self.restart_and_update_clicked()

    def restart_and_update_clicked(self) -> None:
        if self._busy:
            return
        st = self.update_service.status()
        if not st.installer_path or st.state != UpdateState.READY_TO_INSTALL:
            return

        ctl = self.update_service.ctl
        worker_running = ctl is not None and ctl.snapshot().state != RunState.STOPPED
        msg = (
            f"Install Automation {st.latest_version}?\n\n"
            "• User data in the selected data folder will be preserved.\n"
        )
        if worker_running:
            msg += (
                "• The running worker will be asked to stop gracefully after its current deed "
                "before the installer runs and Automation relaunches."
            )
        else:
            msg += "• Automation will close, apply the verified installer, and relaunch automatically."

        if QMessageBox.question(
            self,
            f"{APP_NAME} - Restart and Update",
            msg,
            SB.Yes | SB.No,
            SB.Yes,
        ) != SB.Yes:
            return

        self._busy = True
        st.state = UpdateState.WAITING_FOR_WORKER if worker_running else UpdateState.INSTALLING
        self.apply_status(st)

        thread = QThread(self)
        worker = _InstallWorker(self.update_service, wait_timeout_s=60.0)
        worker.moveToThread(thread)
        self._threads.append((thread, worker))
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_install_finished, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(int, int, int)
    def _on_download_progress(self, downloaded: int, total: int, percent: int) -> None:
        self.progress_bar.show()
        self.progress_bar.setValue(percent)
        if total > 0:
            self.fields["size"].setText(f"{_fmt_size(downloaded)} / {_fmt_size(total)}")
        else:
            self.fields["size"].setText(_fmt_size(downloaded))

    @Slot(object)
    def _on_worker_finished(self, st: UpdateStatus) -> None:
        self._busy = False
        for t, _w in self._threads:
            if t.isRunning():
                t.quit()
        self.apply_status(st)

    @Slot(object)
    def _on_install_finished(self, st: UpdateStatus) -> None:
        self._busy = False
        for t, _w in self._threads:
            if t.isRunning():
                t.quit()
        self.apply_status(st)
        if st.state == UpdateState.RESTARTING:
            if self.on_request_app_close:
                self.on_request_app_close()
        elif st.error_message:
            QMessageBox.warning(self, f"{APP_NAME} - Update Postponed", st.error_message)

    @Slot()
    def _cleanup_finished_threads(self) -> None:
        for pair in list(self._threads):
            t, w = pair
            if not t.isRunning():
                self._threads.remove(pair)
                w.deleteLater()
                t.deleteLater()

    def _on_target_version_changed(self, idx: int) -> None:
        if self._busy or idx < 0:
            return
        ver = self.cmb_target_version.itemData(idx)
        if not ver:
            return
        try:
            st = self.update_service.select_target_version(str(ver))
            self.apply_status(st)
        except Exception as exc:
            QMessageBox.warning(self, f"{APP_NAME} - Version Selection", str(exc))

    def _on_rollback_version_changed(self, idx: int) -> None:
        if self._busy or idx < 0:
            return
        ver = self.cmb_rollback_version.itemData(idx)
        if not ver:
            return
        try:
            st = self.update_service.select_rollback_version(str(ver))
            self.apply_status(st)
        except Exception as exc:
            QMessageBox.warning(self, f"{APP_NAME} - Rollback Selection", str(exc))

    def _import_rollback_exe_clicked(self) -> None:
        if self._busy:
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            f"{APP_NAME} - Select Older Installer (.exe)",
            "",
            "Windows Installer (*.exe)",
        )
        if not chosen:
            return
        src = Path(chosen)
        try:
            ver, _dest, st = self.update_service.import_local_rollback_installer(src)
        except ValueError as exc:
            if "Could not detect installer version" in str(exc):
                ver_text, ok = QInputDialog.getText(
                    self,
                    f"{APP_NAME} - Installer Version",
                    f"Enter the version of '{src.name}' (e.g. 1.0.2):",
                    QLineEdit.EchoMode.Normal,
                )
                if not ok or not ver_text.strip():
                    return
                try:
                    ver, _dest, st = self.update_service.import_local_rollback_installer(
                        src,
                        version_override=ver_text.strip(),
                    )
                except Exception as inner_exc:
                    QMessageBox.warning(self, f"{APP_NAME} - Import Rollback Installer", str(inner_exc))
                    return
            else:
                QMessageBox.warning(self, f"{APP_NAME} - Import Rollback Installer", str(exc))
                return
        except Exception as exc:
            QMessageBox.warning(self, f"{APP_NAME} - Import Rollback Installer", str(exc))
            return

        self.apply_status(st)
        QMessageBox.information(
            self,
            f"{APP_NAME} - Rollback Ready",
            f"Imported v{ver} from '{src.name}'. Select it in 'Rollback version' and click 'Rollback and Restart' when ready.",
        )

    def _delete_newer_updates_clicked(self) -> None:
        if self._busy:
            return
        newer = self.update_service.newer_cached_installers()
        if not newer:
            QMessageBox.information(self, f"{APP_NAME} - Delete Updates", "No newer downloaded update files found.")
            return
        names = "\n".join(f"• {p.name}" for p in newer[:8])
        if len(newer) > 8:
            names += f"\n• ...and {len(newer) - 8} more"
        if QMessageBox.question(
            self,
            f"{APP_NAME} - Delete Newer Updates",
            f"Delete {len(newer)} downloaded newer update file(s)?\n\n{names}\n\nUser data in data/ will not be touched.",
            SB.Yes | SB.No,
            SB.Yes,
        ) != SB.Yes:
            return
        deleted = self.update_service.delete_downloaded_updates()
        self.apply_status(self.update_service.status())
        QMessageBox.information(
            self,
            f"{APP_NAME} - Delete Updates",
            f"Deleted {len(deleted)} downloaded update file(s).",
        )

    def rollback_and_restart_clicked(self) -> None:
        if self._busy:
            return
        ver = str(self.cmb_rollback_version.currentData() or "").strip()
        if not ver:
            return
        st = self.update_service.status()
        delete_newer = self.chk_delete_newer.isChecked()
        newer_files = self.update_service.newer_cached_installers(ver) if delete_newer else []
        ctl = self.update_service.ctl
        worker_running = ctl is not None and ctl.snapshot().state != RunState.STOPPED

        msg = (
            f"Roll back Automation from v{st.installed_version} to v{ver}?\n\n"
            "• User data in data/ (.env, Excel files, logs, downloads) will be preserved.\n"
        )
        if delete_newer and newer_files:
            msg += f"• {len(newer_files)} newer downloaded update file(s) will be deleted cleanly.\n"
        elif delete_newer:
            msg += "• Any newer cached update installers will be removed cleanly.\n"
        if worker_running:
            msg += (
                "• The running worker will be asked to stop gracefully after its current deed "
                "before the rollback installer runs and Automation relaunches."
            )
        else:
            msg += "• Automation will close, run the selected older installer, and relaunch automatically."

        if QMessageBox.question(
            self,
            f"{APP_NAME} - Rollback Version",
            msg,
            SB.Yes | SB.No,
            SB.No,
        ) != SB.Yes:
            return

        self._busy = True
        st.state = UpdateState.WAITING_FOR_WORKER if worker_running else UpdateState.INSTALLING
        self.apply_status(st)

        thread = QThread(self)
        worker = _RollbackWorker(self.update_service, ver, delete_newer=delete_newer, wait_timeout_s=60.0)
        worker.moveToThread(thread)
        self._threads.append((thread, worker))
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_download_progress, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._on_install_finished, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    def _view_release_notes(self) -> None:
        st = self.update_service.status()
        dlg = ReleaseNotesDialog(st.latest_version, st.release_date, st.release_notes, parent=self)
        dlg.exec()

    def shutdown(self) -> None:
        self.update_service.cancel_download()
        for t, _w in list(self._threads):
            if t.isRunning():
                t.quit()
                t.wait(2000)
