from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QRadioButton, QSpinBox, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..core.access import AccessSession, Level
from ..core.controller import Controller, RunState
from ..core.downloads_service import DownloadEntry, DownloadsService, ZipExportResult
from ..core.paths import APP_NAME
from .components import ActionButton, DataTable, EmptyState, SearchField

SB = QMessageBox.StandardButton


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB ({n:,} bytes)"
    return f"{n / (1024 * 1024):.2f} MB ({n:,} bytes)"


class _SizeSortItem(QTableWidgetItem):
    def __init__(self, text: str, sort_val: int):
        super().__init__(text)
        self._sort_val = sort_val

    def __lt__(self, other):
        if isinstance(other, _SizeSortItem):
            return self._sort_val < other._sort_val
        return super().__lt__(other)


class DownloadDetailsDialog(QDialog):
    def __init__(self, entry: DownloadEntry, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} - File Details")
        self.resize(500, 260)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        card = QFrame(objectName="card")
        grid = QGridLayout(card)
        grid.setContentsMargins(16, 14, 16, 14)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(8)
        rows = [
            ("Name", entry.name),
            ("Type", entry.item_type),
            ("Relative Path", entry.rel_path),
            ("Full Path", str(entry.full_path)),
            ("Size", "-" if entry.is_dir else _fmt_bytes(entry.size_bytes)),
            ("Modified Time", entry.modified_display),
        ]
        for idx, (k_txt, v_txt) in enumerate(rows):
            k = QLabel(k_txt, objectName="key")
            v = QLabel(v_txt, objectName="value")
            v.setWordWrap(True)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(k, idx, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, idx, 1)
        grid.setColumnStretch(1, 1)
        root.addWidget(card, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn = ActionButton("Close", "primary", parent=self)
        btn.clicked.connect(self.accept)
        btn_row.addWidget(btn)
        root.addLayout(btn_row)


class _ZipExportWorker(QObject):
    finished = Signal(object, str)

    def __init__(
        self,
        service: DownloadsService,
        dest_zip: Path,
        mode: str,
        count: int | None,
        deed_numbers: str,
        system_id: str,
    ):
        super().__init__()
        self.service = service
        self.dest_zip = dest_zip
        self.mode = mode
        self.count = count
        self.deed_numbers = deed_numbers
        self.system_id = system_id

    def run(self) -> None:
        try:
            res = self.service.export_deeds_zip(
                dest_zip=self.dest_zip,
                mode=self.mode,
                count=self.count,
                deed_numbers=self.deed_numbers,
                system_id=self.system_id,
            )
            self.finished.emit(res, "")
        except Exception as exc:
            self.finished.emit(None, str(exc))


class DeedsZipDialog(QDialog):
    """Choose how deed folders in downloads/ should be packaged into a ZIP archive."""

    def __init__(self, downloads_service: DownloadsService, parent=None):
        super().__init__(parent)
        self.downloads_service = downloads_service
        self.setWindowTitle(f"{APP_NAME} - Download Deeds ZIP")
        self.resize(520, 320)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        card = QFrame(objectName="card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        lay.addWidget(QLabel("Export Deed Folders as ZIP", objectName="section_title"))
        self.lbl_counts = QLabel("", objectName="muted")
        self.lbl_counts.setWordWrap(True)
        lay.addWidget(self.lbl_counts)

        self.rb_all = QRadioButton("Download all deed folders (includes previously downloaded)")
        self.rb_all.setChecked(True)
        lay.addWidget(self.rb_all)

        count_row = QHBoxLayout()
        count_row.setSpacing(8)
        self.rb_count = QRadioButton("Download number of new deed folders (skips previously downloaded):")
        self.spin_count = QSpinBox()
        self.spin_count.setRange(1, 99999)
        self.spin_count.setValue(5)
        self.spin_count.setEnabled(False)
        self.spin_count.setMinimumWidth(96)
        self.spin_count.setMinimumHeight(32)
        count_row.addWidget(self.rb_count)
        count_row.addWidget(self.spin_count)
        count_row.addStretch(1)
        lay.addLayout(count_row)

        deeds_row = QHBoxLayout()
        deeds_row.setSpacing(8)
        self.rb_deeds = QRadioButton("Download specific deed numbers (comma-separated):")
        self.edit_deeds = QLineEdit()
        self.edit_deeds.setPlaceholderText("e.g. 1896, 2001, 2045")
        self.edit_deeds.setEnabled(False)
        deeds_row.addWidget(self.rb_deeds)
        deeds_row.addWidget(self.edit_deeds, 1)
        lay.addLayout(deeds_row)

        note = QLabel(
            "Note: 'Number of new deed folders' automatically remembers previously exported deeds so they are "
            "not downloaded again. 'All' and 'Specific deed numbers' can re-download any deed folder.",
            objectName="muted",
        )
        note.setWordWrap(True)
        lay.addWidget(note)
        root.addWidget(card)

        btn_row = QHBoxLayout()
        self.btn_clear_history = ActionButton("Reset Count History", "secondary", parent=self)
        btn_row.addWidget(self.btn_clear_history)
        btn_row.addStretch(1)
        btn_cancel = ActionButton("Cancel", "secondary", parent=self)
        self.btn_export = ActionButton("Choose ZIP Location...", "primary", "downloads", parent=self)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self.btn_export)
        root.addLayout(btn_row)

        self.rb_all.toggled.connect(self._sync_inputs)
        self.rb_count.toggled.connect(self._sync_inputs)
        self.rb_deeds.toggled.connect(self._sync_inputs)
        self.btn_clear_history.clicked.connect(self._clear_history)
        btn_cancel.clicked.connect(self.reject)
        self.btn_export.clicked.connect(self._on_accept)

        self._refresh_counts()

    def _sync_inputs(self) -> None:
        self.spin_count.setEnabled(self.rb_count.isChecked())
        self.edit_deeds.setEnabled(self.rb_deeds.isChecked())

    def _refresh_counts(self) -> None:
        folders = self.downloads_service.list_deed_folders()
        new_count = sum(1 for f in folders if not f.already_exported)
        hist_count = len(self.downloads_service.load_zip_history())
        self.lbl_counts.setText(
            f"{len(folders)} deed folder(s) available in downloads/  |  "
            f"{new_count} not yet downloaded in ZIP exports ({hist_count} tracked in history)"
        )
        self.btn_clear_history.setEnabled(hist_count > 0)
        if new_count > 0:
            self.spin_count.setValue(min(self.spin_count.value(), new_count))

    def _clear_history(self) -> None:
        if QMessageBox.question(
            self,
            f"{APP_NAME} - Reset ZIP History",
            "Reset the record of previously downloaded deeds so Count mode starts fresh?",
            SB.Yes | SB.No,
            SB.No,
        ) != SB.Yes:
            return
        cleared = self.downloads_service.clear_zip_history()
        self._refresh_counts()
        QMessageBox.information(
            self,
            f"{APP_NAME} - Reset ZIP History",
            f"Cleared {cleared} folder(s) from ZIP export history.",
        )

    def selected_options(self) -> tuple[str, int | None, str]:
        if self.rb_count.isChecked():
            return "count", int(self.spin_count.value()), ""
        if self.rb_deeds.isChecked():
            return "deed_numbers", None, self.edit_deeds.text().strip()
        return "all", None, ""

    def _on_accept(self) -> None:
        mode, count, deeds_text = self.selected_options()
        try:
            selected, skipped, missing = self.downloads_service.select_deed_folders(
                mode=mode,
                count=count,
                deed_numbers=deeds_text,
            )
        except Exception as exc:
            QMessageBox.warning(self, f"{APP_NAME} - Download Deeds ZIP", str(exc))
            return
        if missing:
            proceed = QMessageBox.question(
                self,
                f"{APP_NAME} - Some Deeds Not Found",
                f"{len(selected)} deed folder(s) matched.\n"
                f"Missing deed number(s): {', '.join(missing)}\n\n"
                "Continue exporting the matched folders?",
                SB.Yes | SB.No,
                SB.Yes,
            )
            if proceed != SB.Yes:
                return
        elif skipped and mode == "count" and count is not None and len(selected) < count:
            QMessageBox.information(
                self,
                f"{APP_NAME} - Remaining New Deeds",
                f"Only {len(selected)} new (not previously downloaded) deed folder(s) remain; all {len(selected)} will be exported.",
            )
        self.accept()


class DownloadsTab(QWidget):
    """View-only-by-default Downloads browser with search, details, and System Access Key Recycle Bin deletion."""

    def __init__(
        self,
        downloads_service: DownloadsService,
        access_session: AccessSession,
        ctl: Controller,
        on_toast=None,
    ):
        super().__init__()
        self.downloads_service = downloads_service
        self.access_session = access_session
        self.ctl = ctl
        self.on_toast = on_toast

        self._current_rel = ""
        self._entries: list[DownloadEntry] = []
        self._unlocked_system_id: str = ""
        self._zip_busy = False
        self._threads: list[tuple[QThread, QObject]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        bar = QFrame(objectName="card")
        bar_wrap = QVBoxLayout(bar)
        bar_wrap.setContentsMargins(16, 12, 16, 12)
        bar_wrap.setSpacing(10)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.btn_up = ActionButton("Up", "secondary", "chevron-left", parent=self)
        self.btn_refresh = ActionButton("Refresh", "secondary", "updates", parent=self)
        path_pill = QFrame(objectName="path_pill")
        path_l = QHBoxLayout(path_pill)
        path_l.setContentsMargins(10, 4, 10, 4)
        self.lbl_path = QLabel("downloads/", objectName="value")
        self.lbl_path.setWordWrap(False)
        path_l.addWidget(self.lbl_path)
        self.search_input = SearchField("Search files or folders...")
        self.search_input.setMinimumWidth(260)
        row1.addWidget(self.btn_up)
        row1.addWidget(self.btn_refresh)
        row1.addWidget(path_pill, 1)
        row1.addWidget(self.search_input, 1)
        bar_wrap.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.btn_open = ActionButton("Open", "primary", parent=self)
        self.btn_explorer = ActionButton("Open Folder", "secondary", "files", parent=self)
        self.btn_details = ActionButton("Details", "secondary", "info", parent=self)
        self.btn_export_zip = ActionButton("Download Deeds ZIP...", "secondary", "downloads", parent=self)
        self.lock_badge = QLabel("Locked (View-only)", objectName="badge_locked")
        self.lock_badge.setFixedHeight(28)
        self.btn_unlock = ActionButton("Unlock Delete...", "secondary", "lock", parent=self)
        self.btn_delete = ActionButton("Delete to Recycle Bin...", "danger", parent=self)

        row2.addWidget(self.btn_open)
        row2.addWidget(self.btn_explorer)
        row2.addWidget(self.btn_details)
        row2.addWidget(self.btn_export_zip)
        row2.addStretch(1)
        row2.addWidget(self.lock_badge)
        row2.addWidget(self.btn_unlock)
        row2.addWidget(self.btn_delete)
        bar_wrap.addLayout(row2)
        root.addWidget(bar)

        self.lbl_status = QLabel("", objectName="muted")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self.table = DataTable(["Name", "Type", "Size", "Modified Time"], multi_select=True)
        dl_hdr = self.table.horizontalHeader()
        dl_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in ((1, 110), (2, 130), (3, 170)):
            self.table.setColumnWidth(col, width)
        root.addWidget(self.table, 1)

        self.empty_state = EmptyState(
            "Downloads folder is empty",
            "Downloaded PDFs, extracted crops, and deed folders will appear here.",
            "downloads",
        )
        self.empty_state.hide()
        root.addWidget(self.empty_state, 1)

        self.btn_up.clicked.connect(self._go_up)
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_explorer.clicked.connect(self._reveal_selected)
        self.btn_details.clicked.connect(self._show_details)
        self.btn_export_zip.clicked.connect(self._on_export_zip_clicked)
        self.btn_unlock.clicked.connect(self._on_unlock_clicked)
        self.btn_delete.clicked.connect(self._on_delete_clicked)
        self.search_input.textChanged.connect(self._apply_search)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        self.table.itemSelectionChanged.connect(self._update_buttons)

        self.refresh()

    def _current_system_id(self) -> str:
        return self.ctl.paths.system_id

    def sync_access_state(self, current_system_id: str | None = None) -> None:
        sys_id = (current_system_id if current_system_id is not None else self._current_system_id()).strip()
        if self._unlocked_system_id and sys_id != self._unlocked_system_id:
            if not self.access_session.has(Level.MASTER):
                self.access_session.lock()
            self._unlocked_system_id = ""

        master_unlocked = self.access_session.has(Level.MASTER)
        unlocked = master_unlocked or (self.access_session.has(Level.SYSTEM) and bool(sys_id))
        if not unlocked:
            self._unlocked_system_id = ""

        if master_unlocked:
            self.lock_badge.setText("Master Unlocked - All Folders")
            self.lock_badge.setToolTip("Master Access Key authorizes protected actions in all Downloads folders.")
        else:
            self.lock_badge.setText(f"Unlocked ({sys_id})" if unlocked else "Locked (View-only)")
            self.lock_badge.setToolTip("")
        badge_name = "badge_unlocked" if unlocked else "badge_locked"
        if self.lock_badge.objectName() != badge_name:
            self.lock_badge.setObjectName(badge_name)
            self.lock_badge.style().unpolish(self.lock_badge)
            self.lock_badge.style().polish(self.lock_badge)
        self.btn_unlock.setText("Lock" if unlocked else "Unlock Delete...")
        self._update_buttons()

    def _selected_entries(self) -> list[DownloadEntry]:
        rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()})
        selected: list[DownloadEntry] = []
        for r in rows:
            item = self.table.item(r, 0)
            if item is not None:
                entry = item.data(Qt.ItemDataRole.UserRole)
                if isinstance(entry, DownloadEntry):
                    selected.append(entry)
        return selected

    def _update_buttons(self) -> None:
        selected = self._selected_entries()
        has_sel = bool(selected)
        self.btn_up.setEnabled(bool(self._current_rel))
        self.btn_open.setEnabled(len(selected) == 1)
        self.btn_details.setEnabled(len(selected) == 1)
        has_deed_folders = bool(self.downloads_service.list_deed_folders())
        self.btn_export_zip.setEnabled((not self._zip_busy) and has_deed_folders)
        master_unlocked = self.access_session.has(Level.MASTER)
        system_unlocked = self.access_session.has(Level.SYSTEM) and bool(self._current_system_id())
        self.btn_delete.setEnabled(has_sel and (master_unlocked or system_unlocked))

    def refresh(self) -> None:
        res = self.downloads_service.list_directory(self._current_rel)
        self._entries = res.entries
        self._current_rel = res.rel_dir
        self.lbl_path.setText(f"downloads/{res.rel_dir}" if res.rel_dir else "downloads/")

        if res.error:
            self.lbl_status.setText(res.error)
            self.lbl_status.setObjectName("error")
        else:
            self.lbl_status.setText(f"{len(res.entries)} item(s)")
            self.lbl_status.setObjectName("muted")
        self.lbl_status.style().unpolish(self.lbl_status)
        self.lbl_status.style().polish(self.lbl_status)

        self._apply_search()
        self.sync_access_state()

    def _apply_search(self) -> None:
        term = self.search_input.text().strip().lower()
        visible = [e for e in self._entries if not term or term in e.name.lower() or term in e.item_type.lower()]

        if not visible:
            self.table.setRowCount(0)
            self.table.hide()
            self.empty_state.set_message(
                "No matching items" if term else "Downloads folder is empty",
                "Try a different search query." if term else "Downloaded PDFs, extracted crops, and deed folders appear here.",
            )
            self.empty_state.show()
            self._update_buttons()
            return

        self.empty_state.hide()
        self.table.show()
        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(visible))
        for r, entry in enumerate(visible):
            name_item = QTableWidgetItem(entry.name)
            name_item.setData(Qt.ItemDataRole.UserRole, entry)
            name_item.setToolTip(str(entry.full_path))
            type_item = QTableWidgetItem(entry.item_type)
            size_item = _SizeSortItem(entry.size_display, -1 if entry.is_dir else entry.size_bytes)
            mod_item = QTableWidgetItem(entry.modified_display)
            self.table.setItem(r, 0, name_item)
            self.table.setItem(r, 1, type_item)
            self.table.setItem(r, 2, size_item)
            self.table.setItem(r, 3, mod_item)
        self.table.setSortingEnabled(was_sorting)
        self._update_buttons()

    def navigate_to(self, rel_dir: str) -> None:
        self._current_rel = rel_dir
        self.search_input.clear()
        self.refresh()

    def _go_up(self) -> None:
        if not self._current_rel:
            return
        parent = Path(self._current_rel).parent
        self._current_rel = "" if str(parent) == "." else parent.as_posix()
        self.search_input.clear()
        self.refresh()

    def _on_double_click(self, row: int, _col: int) -> None:
        item = self.table.item(row, 0)
        if item is None:
            return
        entry = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, DownloadEntry):
            return
        if entry.is_dir:
            self.navigate_to(entry.rel_path)
        else:
            self._open_entry(entry)

    def _open_selected(self) -> None:
        sel = self._selected_entries()
        if len(sel) != 1:
            return
        entry = sel[0]
        if entry.is_dir:
            self.navigate_to(entry.rel_path)
        else:
            self._open_entry(entry)

    def _show_details(self) -> None:
        sel = self._selected_entries()
        if len(sel) != 1:
            return
        DownloadDetailsDialog(sel[0], parent=self).exec()

    def _open_entry(self, entry: DownloadEntry) -> None:
        try:
            self.downloads_service.open_item(entry.rel_path)
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not open {entry.name}: {exc}")

    def _reveal_selected(self) -> None:
        sel = self._selected_entries()
        target = sel[0].rel_path if sel else self._current_rel
        try:
            self.downloads_service.reveal_in_explorer(target)
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not open Explorer: {exc}")

    def _on_export_zip_clicked(self) -> None:
        if self._zip_busy:
            return
        if not self.downloads_service.list_deed_folders():
            QMessageBox.information(self, f"{APP_NAME} - Download Deeds ZIP", "No deed folders found in downloads/.")
            return
        dlg = DeedsZipDialog(self.downloads_service, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        mode, count, deed_numbers = dlg.selected_options()
        default_name = f"Automation_Deeds_{time.strftime('%Y%m%d_%H%M%S')}.zip"
        dest_file, _ = QFileDialog.getSaveFileName(
            self,
            f"{APP_NAME} - Save Deeds ZIP",
            str(Path.home() / "Downloads" / default_name),
            "ZIP Archive (*.zip);;All Files (*)",
        )
        if not dest_file:
            return
        self.start_zip_export_async(Path(dest_file), mode=mode, count=count, deed_numbers=deed_numbers)

    def start_zip_export_async(
        self,
        dest_zip: Path,
        mode: str = "all",
        count: int | None = None,
        deed_numbers: str = "",
    ) -> None:
        if self._zip_busy:
            return
        self._zip_busy = True
        self._update_buttons()
        self.lbl_status.setText("Packaging deed folder(s) into ZIP...")
        self.lbl_status.setObjectName("muted")
        self.lbl_status.style().unpolish(self.lbl_status)
        self.lbl_status.style().polish(self.lbl_status)

        thread = QThread(self)
        worker = _ZipExportWorker(
            self.downloads_service,
            Path(dest_zip),
            mode=mode,
            count=count,
            deed_numbers=deed_numbers,
            system_id=self._current_system_id(),
        )
        worker.moveToThread(thread)
        self._threads.append((thread, worker))
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_zip_finished, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object, str)
    def _on_zip_finished(self, result: object, error: str) -> None:
        self._zip_busy = False
        for t, _w in self._threads:
            if t.isRunning():
                t.quit()
        self._update_buttons()
        if error or not isinstance(result, ZipExportResult):
            self.lbl_status.setText(f"ZIP export failed: {error or 'Unknown error'}")
            self.lbl_status.setObjectName("error")
            self.lbl_status.style().unpolish(self.lbl_status)
            self.lbl_status.style().polish(self.lbl_status)
            QMessageBox.warning(self, f"{APP_NAME} - Download Deeds ZIP", error or "Could not create ZIP archive.")
            return

        msg = (
            f"Exported {len(result.exported_folders)} deed folder(s) "
            f"({result.file_count} file(s), {_fmt_bytes(result.total_bytes)}) to {result.zip_path.name}."
        )
        self.lbl_status.setText(msg)
        self.lbl_status.setObjectName("ok")
        self.lbl_status.style().unpolish(self.lbl_status)
        self.lbl_status.style().polish(self.lbl_status)
        if self.on_toast:
            self.on_toast("Deeds ZIP Exported", msg, "success")

    @Slot()
    def _cleanup_finished_threads(self) -> None:
        for pair in list(self._threads):
            t, w = pair
            if not t.isRunning():
                self._threads.remove(pair)
                w.deleteLater()
                t.deleteLater()

    def shutdown(self) -> None:
        for t, _w in list(self._threads):
            if t.isRunning():
                t.quit()
                t.wait(2000)

    def _on_unlock_clicked(self) -> None:
        if self.access_session.has(Level.SYSTEM):
            self.access_session.lock()
            self._unlocked_system_id = ""
            self.sync_access_state()
            return

        sys_id = self._current_system_id()
        prompt = (
            f"Enter System Access Key for {sys_id} or Master Access Key:"
            if sys_id else "Enter Master Access Key:"
        )
        code, ok = QInputDialog.getText(
            self,
            f"{APP_NAME} - Unlock Downloads Deletion",
            prompt,
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return
        if not self.access_session.unlock(Level.SYSTEM, code, system_id=sys_id or None):
            message = (
                f"Invalid System Access Key for {sys_id} or Master Access Key."
                if sys_id else "Invalid Master Access Key."
            )
            QMessageBox.warning(
                self,
                APP_NAME,
                message,
            )
            self.sync_access_state(sys_id)
            return
        self._unlocked_system_id = "" if self.access_session.has(Level.MASTER) else sys_id
        self.sync_access_state(sys_id)
        if self.on_toast:
            detail = (
                "Master authorization enabled for all Downloads folders."
                if self.access_session.has(Level.MASTER)
                else f"Recycle Bin deletion unlocked for {sys_id}."
            )
            self.on_toast("Downloads Unlocked", detail, "info")

    def _on_delete_clicked(self) -> None:
        selected = self._selected_entries()
        if not selected:
            return
        sys_id = self._current_system_id()
        if not self.access_session.has(Level.MASTER) and not (
            self.access_session.has(Level.SYSTEM) and sys_id
        ):
            QMessageBox.warning(
                self,
                APP_NAME,
                f"Unlock with the System Access Key for {sys_id} or the Master Access Key first.",
            )
            return

        rel_paths = [e.rel_path for e in selected]
        try:
            summary = self.downloads_service.summarize_targets(rel_paths)
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return

        lines = [
            f"Move {summary.item_count} selected item(s) to the Windows Recycle Bin?",
            f"Files: {summary.file_count}  |  Folders: {summary.folder_count}",
            f"Total size: {_fmt_bytes(summary.total_bytes)}",
        ]
        if self.ctl.state != RunState.STOPPED:
            lines.append("")
            lines.append("WARNING: Automation worker is currently running! Deleting active files may disrupt the run.")

        if QMessageBox.question(
            self,
            f"{APP_NAME} - Confirm Recycle Bin Delete",
            "\n".join(lines),
            SB.Yes | SB.No,
            SB.No,
        ) != SB.Yes:
            return

        try:
            res = self.downloads_service.delete_items(rel_paths, self.access_session, sys_id)
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            self.sync_access_state(sys_id)
            return

        self.refresh()
        if res.failed:
            fail_lines = "\n".join(f"• {p.name}: {err}" for p, err in res.failed)
            QMessageBox.warning(
                self,
                APP_NAME,
                f"Deleted {len(res.deleted)} item(s), but {len(res.failed)} failed:\n\n{fail_lines}",
            )
        else:
            self.lbl_status.setText(f"Moved {len(res.deleted)} item(s) to the Recycle Bin.")
            self.lbl_status.setObjectName("ok")
            self.lbl_status.style().unpolish(self.lbl_status)
            self.lbl_status.style().polish(self.lbl_status)
            if self.on_toast:
                self.on_toast("Deleted to Recycle Bin", f"Moved {len(res.deleted)} item(s).", "success")
