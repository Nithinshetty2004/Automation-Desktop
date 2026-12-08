from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...core.access import AccessSession, Level
from ...core.paths import APP_NAME
from ...core.workspace_files_service import (
    WorkspaceEntry, WorkspaceFilesError, WorkspaceFilesService,
)
from ..components import ActionButton, DataTable, EmptyState, PageHeader, SearchField

SB = QMessageBox.StandardButton


class ExplorerPage(QWidget):
    """Master-key-gated file manager for folders inside the application root."""

    def __init__(
        self,
        files_service: WorkspaceFilesService,
        access_session: AccessSession,
        on_toast=None,
    ):
        super().__init__()
        self.files_service = files_service
        self.access_session = access_session
        self.on_toast = on_toast
        self._current_rel = ""
        self._entries: list[WorkspaceEntry] = []
        self._was_master_unlocked = False

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        toolbar = QFrame(objectName="card")
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(16, 12, 16, 12)
        toolbar_layout.setSpacing(10)

        navigation = QHBoxLayout()
        navigation.setSpacing(8)
        self.btn_up = ActionButton("Up", "secondary", "chevron-left", parent=self)
        self.btn_refresh = ActionButton("Refresh", "secondary", "updates", parent=self)
        path_pill = QFrame(objectName="path_pill")
        path_l = QHBoxLayout(path_pill)
        path_l.setContentsMargins(10, 4, 10, 4)
        self.lbl_path = QLabel("Application root", objectName="value")
        self.lbl_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_path.setWordWrap(False)
        path_l.addWidget(self.lbl_path)
        self.search_input = SearchField("Search current folder...")
        self.search_input.setMinimumWidth(220)
        self.lock_badge = QLabel("Master Locked", objectName="badge_locked")
        self.lock_badge.setFixedHeight(28)
        self.btn_master = ActionButton("Unlock Master Key...", "primary", "security", parent=self)
        navigation.addWidget(self.btn_up)
        navigation.addWidget(self.btn_refresh)
        navigation.addWidget(path_pill, 1)
        navigation.addWidget(self.search_input, 1)
        navigation.addWidget(self.lock_badge)
        navigation.addWidget(self.btn_master)
        toolbar_layout.addLayout(navigation)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.btn_open = ActionButton("Open", "secondary", parent=self)
        self.btn_reveal = ActionButton("Open Folder", "secondary", "files", parent=self)
        self.btn_new_file = ActionButton("New File", "secondary", parent=self)
        self.btn_new_folder = ActionButton("New Folder", "secondary", parent=self)
        self.btn_rename = ActionButton("Rename", "secondary", parent=self)
        self.btn_copy = ActionButton("Copy To...", "secondary", parent=self)
        self.btn_move = ActionButton("Move To...", "secondary", parent=self)
        self.btn_delete = ActionButton("Delete...", "danger", parent=self)
        for button in (
            self.btn_open,
            self.btn_reveal,
            self.btn_new_file,
            self.btn_new_folder,
            self.btn_rename,
            self.btn_copy,
            self.btn_move,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        actions.addWidget(self.btn_delete)
        toolbar_layout.addLayout(actions)
        root.addWidget(toolbar)

        self.lbl_status = QLabel("", objectName="muted")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self.table = DataTable(["Name", "Type", "Size", "Modified Time"], multi_select=True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in ((1, 120), (2, 130), (3, 170)):
            self.table.setColumnWidth(column, width)
        root.addWidget(self.table, 1)

        self.empty_state = EmptyState(
            "Unlock to browse application files",
            "Enter the Master Access Key to view and manage folders inside the application root.",
            "security",
        )
        self.empty_state.hide()
        root.addWidget(self.empty_state, 1)

        self.btn_master.clicked.connect(self._toggle_master_access)
        self.btn_up.clicked.connect(self._go_up)
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_reveal.clicked.connect(self._reveal_selected)
        self.btn_new_file.clicked.connect(self._create_file)
        self.btn_new_folder.clicked.connect(self._create_folder)
        self.btn_rename.clicked.connect(self._rename_selected)
        self.btn_copy.clicked.connect(self._copy_selected)
        self.btn_move.clicked.connect(self._move_selected)
        self.btn_delete.clicked.connect(self._delete_selected)
        self.search_input.textChanged.connect(self._apply_search)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        self.sync_access_state()

    def sync_access_state(self) -> None:
        unlocked = self.access_session.has(Level.MASTER)
        if not unlocked:
            if self._was_master_unlocked:
                self._current_rel = ""
                self._entries.clear()
                self.search_input.clear()
                self.lbl_path.setText("Application root")
                self.lbl_status.setText("")
                self.table.setRowCount(0)
                self.table.hide()
                self.empty_state.set_message(
                    "Unlock to browse application files",
                    "Enter the Master Access Key to view and manage folders inside the application root.",
                )
            self.table.hide()
            self.empty_state.show()
            self._was_master_unlocked = False
            self.lock_badge.setText("Master Locked")
            self.lock_badge.setToolTip("Unlock with the Master Access Key to browse application folders.")
            self.btn_master.setText("Unlock Master Key...")
        else:
            was_unlocked = self._was_master_unlocked
            self._was_master_unlocked = True
            self.lock_badge.setText("Master Unlocked")
            self.lock_badge.setToolTip("Master access is active for folders inside the application root.")
            self.btn_master.setText("Lock Master Session")
            if not was_unlocked:
                self.refresh()
        self._update_buttons()

    def _toggle_master_access(self) -> None:
        if self.access_session.has(Level.MASTER):
            self.access_session.lock()
            self.sync_access_state()
            return

        code, ok = QInputDialog.getText(
            self,
            f"{APP_NAME} - Workspace Access",
            "Enter Master Access Key:",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return
        if not self.access_session.unlock(Level.MASTER, code):
            QMessageBox.warning(self, APP_NAME, "Invalid Master Access Key.")
            self.sync_access_state()
            return
        self.sync_access_state()
        if self.on_toast:
            self.on_toast("Workspace Unlocked", "Application folders are now available.", "success")

    def _selected_entries(self) -> list[WorkspaceEntry]:
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        selected = []
        for row in rows:
            item = self.table.item(row, 0)
            entry = item.data(Qt.ItemDataRole.UserRole) if item else None
            if isinstance(entry, WorkspaceEntry):
                selected.append(entry)
        return selected

    def _update_buttons(self) -> None:
        unlocked = self.access_session.has(Level.MASTER)
        selected = self._selected_entries()
        self.btn_up.setEnabled(unlocked and bool(self._current_rel))
        self.btn_refresh.setEnabled(unlocked)
        self.search_input.setEnabled(unlocked)
        self.btn_open.setEnabled(unlocked and len(selected) == 1 and not selected[0].is_dir)
        self.btn_reveal.setEnabled(unlocked)
        for button in (self.btn_new_file, self.btn_new_folder):
            button.setEnabled(unlocked)
        for button in (self.btn_rename, self.btn_copy, self.btn_move):
            button.setEnabled(unlocked and len(selected) == 1)
        self.btn_delete.setEnabled(unlocked and bool(selected))

    def refresh(self) -> None:
        if not self.access_session.has(Level.MASTER):
            self.sync_access_state()
            return
        result = self.files_service.list_directory(self._current_rel)
        self._entries = result.entries
        self._current_rel = result.rel_dir
        self.lbl_path.setText(
            str(self.files_service.root / self._current_rel) if self._current_rel else str(self.files_service.root)
        )
        self.lbl_status.setText(result.error or f"{len(result.entries)} item(s)")
        if result.error:
            self.lbl_status.setObjectName("error")
        else:
            self.lbl_status.setObjectName("muted")
        self.lbl_status.style().unpolish(self.lbl_status)
        self.lbl_status.style().polish(self.lbl_status)
        self._apply_search()

    def _apply_search(self) -> None:
        if not self.access_session.has(Level.MASTER):
            return
        term = self.search_input.text().strip().casefold()
        visible = [
            entry for entry in self._entries
            if not term or term in entry.name.casefold() or term in entry.item_type.casefold()
        ]
        if not visible:
            self.table.setRowCount(0)
            self.table.hide()
            self.empty_state.set_message(
                "No matching items" if term else "This folder is empty",
                "Try a different search." if term else "Create a file or folder, or browse to another location.",
            )
            self.empty_state.show()
            self._update_buttons()
            return

        self.empty_state.hide()
        self.table.show()
        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(visible))
        for row, entry in enumerate(visible):
            values = [entry.name, entry.item_type, entry.size_display, entry.modified_display]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, entry)
                    item.setToolTip(str(entry.full_path))
                self.table.setItem(row, column, item)
        self.table.setSortingEnabled(was_sorting)
        self._update_buttons()

    def _go_up(self) -> None:
        if not self._current_rel:
            return
        parent = Path(self._current_rel).parent
        self._current_rel = "" if str(parent) == "." else parent.as_posix()
        self.search_input.clear()
        self.refresh()

    def _on_double_click(self, row: int, _column: int) -> None:
        item = self.table.item(row, 0)
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, WorkspaceEntry):
            return
        if entry.is_dir:
            self._current_rel = entry.rel_path
            self.search_input.clear()
            self.refresh()
        else:
            self._open_entry(entry)

    def _open_selected(self) -> None:
        selected = self._selected_entries()
        if len(selected) == 1:
            self._open_entry(selected[0])

    def _open_entry(self, entry: WorkspaceEntry) -> None:
        if entry.is_dir:
            return
        if entry.full_path.suffix.casefold() in {
            ".bat", ".cmd", ".com", ".exe", ".js", ".msi", ".ps1", ".py", ".vbs",
        }:
            answer = QMessageBox.question(
                self,
                f"{APP_NAME} - Open File",
                f"{entry.name} may run code when opened. Open it with the Windows default app?",
                SB.Yes | SB.No,
                SB.No,
            )
            if answer != SB.Yes:
                return
        self._run_operation(lambda: self.files_service.open_item(entry.rel_path), "File opened.")

    def _reveal_selected(self) -> None:
        selected = self._selected_entries()
        target = selected[0].rel_path if selected else self._current_rel
        self._run_operation(lambda: self.files_service.reveal_in_explorer(target), "Opened in File Explorer.")

    def _new_name(self, title: str, prompt: str) -> str | None:
        name, ok = QInputDialog.getText(self, f"{APP_NAME} - {title}", prompt)
        return name if ok else None

    def _create_file(self) -> None:
        name = self._new_name("New File", "File name:")
        if name is None:
            return
        self._run_operation(lambda: self.files_service.create_file(self._current_rel, name), "File created.")

    def _create_folder(self) -> None:
        name = self._new_name("New Folder", "Folder name:")
        if name is None:
            return
        self._run_operation(lambda: self.files_service.create_folder(self._current_rel, name), "Folder created.")

    def _rename_selected(self) -> None:
        selected = self._selected_entries()
        if len(selected) != 1:
            return
        name = self._new_name("Rename", "New name:", selected[0].name)
        if name is None:
            return
        self._run_operation(
            lambda: self.files_service.rename_item(selected[0].rel_path, name),
            "Item renamed.",
        )

    def _destination_directory(self, title: str) -> str | None:
        path, ok = QInputDialog.getText(
            self,
            f"{APP_NAME} - {title}",
            "Destination folder, relative to the application root (blank for root):",
            text=self._current_rel,
        )
        return path.strip() if ok else None

    def _copy_selected(self) -> None:
        selected = self._selected_entries()
        if len(selected) != 1:
            return
        destination = self._destination_directory("Copy Item")
        if destination is None:
            return
        self._run_operation(
            lambda: self.files_service.copy_item(selected[0].rel_path, destination),
            "Item copied.",
        )

    def _move_selected(self) -> None:
        selected = self._selected_entries()
        if len(selected) != 1:
            return
        destination = self._destination_directory("Move Item")
        if destination is None:
            return
        answer = QMessageBox.question(
            self,
            f"{APP_NAME} - Confirm Move",
            f"Move {selected[0].name} to the selected application folder?",
            SB.Yes | SB.No,
            SB.No,
        )
        if answer != SB.Yes:
            return
        self._run_operation(
            lambda: self.files_service.move_item(selected[0].rel_path, destination),
            "Item moved.",
        )

    def _delete_selected(self) -> None:
        selected = self._selected_entries()
        if not selected:
            return
        try:
            summary = self.files_service.summarize_targets([entry.rel_path for entry in selected])
        except (OSError, WorkspaceFilesError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return
        answer = QMessageBox.warning(
            self,
            f"{APP_NAME} - Confirm Delete",
            f"Move {summary.item_count} selected item(s) to the Windows Recycle Bin?\n"
            f"Files: {summary.file_count}  |  Folders: {summary.folder_count}\n"
            f"Total size: {self._format_size(summary.total_bytes)}\n\n"
            "Deleting application files can affect the current installation or workspace.",
            SB.Yes | SB.No,
            SB.No,
        )
        if answer != SB.Yes:
            return
        try:
            result = self.files_service.delete_items([entry.rel_path for entry in selected])
        except (OSError, WorkspaceFilesError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return
        if result.failed:
            details = "\n".join(f"{path.name}: {error}" for path, error in result.failed)
            QMessageBox.warning(
                self,
                APP_NAME,
                f"Moved {len(result.deleted)} item(s) to the Recycle Bin; some failed:\n\n{details}",
            )
        else:
            self.lbl_status.setText(f"Moved {len(result.deleted)} item(s) to the Recycle Bin.")
            if self.on_toast:
                self.on_toast("Workspace Items Deleted", f"Moved {len(result.deleted)} item(s) to Recycle Bin.", "success")
        self.refresh()

    @staticmethod
    def _format_size(size: int) -> str:
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size / (1024 * 1024):.2f} MB"

    def _run_operation(self, operation, success_message: str) -> None:
        try:
            operation()
        except (OSError, WorkspaceFilesError) as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            self.sync_access_state()
            return
        self.refresh()
        if self.on_toast:
            self.on_toast("Workspace Updated", success_message, "success")
