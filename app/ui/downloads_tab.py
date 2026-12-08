from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ..core.access import AccessSession, Level
from ..core.controller import Controller, RunState
from ..core.downloads_service import DownloadEntry, DownloadsService
from ..core.paths import APP_NAME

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


class DownloadsTab(QWidget):
    """View-only-by-default Downloads browser with System Access Key Recycle Bin deletion."""

    def __init__(
        self,
        downloads_service: DownloadsService,
        access_session: AccessSession,
        ctl: Controller,
    ):
        super().__init__()
        self.downloads_service = downloads_service
        self.access_session = access_session
        self.ctl = ctl

        self._current_rel = ""
        self._entries: list[DownloadEntry] = []
        self._unlocked_system_id: str = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        # Navigation & actions bar
        bar = QFrame(objectName="card")
        bar_l = QHBoxLayout(bar)
        bar_l.setContentsMargins(14, 10, 14, 10)
        bar_l.setSpacing(8)

        self.btn_up = QPushButton("Up")
        self.btn_refresh = QPushButton("Refresh")
        self.lbl_path = QLabel("", objectName="value")
        self.lbl_path.setWordWrap(True)
        self.btn_open = QPushButton("Open")
        self.btn_explorer = QPushButton("Open in Explorer")

        self.lock_badge = QLabel("Locked (View-only)", objectName="badge_locked")
        self.btn_unlock = QPushButton("Unlock Delete...")
        self.btn_delete = QPushButton("Delete to Recycle Bin...", objectName="danger")

        bar_l.addWidget(self.btn_up)
        bar_l.addWidget(self.btn_refresh)
        bar_l.addWidget(self.lbl_path, 1)
        bar_l.addWidget(self.btn_open)
        bar_l.addWidget(self.btn_explorer)
        bar_l.addWidget(self.lock_badge)
        bar_l.addWidget(self.btn_unlock)
        bar_l.addWidget(self.btn_delete)
        root.addWidget(bar)

        self.lbl_status = QLabel("", objectName="muted")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Name", "Type", "Size", "Modified Time"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setDefaultSectionSize(26)
        dl_hdr = self.table.horizontalHeader()
        dl_hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        dl_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in ((1, 100), (2, 100), (3, 165)):
            self.table.setColumnWidth(col, width)
        root.addWidget(self.table, 1)

        self.btn_up.clicked.connect(self._go_up)
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_explorer.clicked.connect(self._reveal_selected)
        self.btn_unlock.clicked.connect(self._on_unlock_clicked)
        self.btn_delete.clicked.connect(self._on_delete_clicked)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        self.table.itemSelectionChanged.connect(self._update_buttons)

        self.refresh()

    def _current_system_id(self) -> str:
        return self.ctl.paths.system_id

    def sync_access_state(self, current_system_id: str | None = None) -> None:
        sys_id = (current_system_id if current_system_id is not None else self._current_system_id()).strip()
        if self._unlocked_system_id and sys_id != self._unlocked_system_id:
            # SYSTEM_ID changed -> invalidate previous system unlock immediately
            self.access_session.lock()
            self._unlocked_system_id = ""

        unlocked = self.access_session.has(Level.SYSTEM) and bool(sys_id)
        if not unlocked:
            self._unlocked_system_id = ""

        self.lock_badge.setText(f"Unlocked ({sys_id})" if unlocked else "Locked (View-only)")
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
        self.btn_delete.setEnabled(has_sel and self.access_session.has(Level.SYSTEM) and bool(self._current_system_id()))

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

        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(res.entries))
        for r, entry in enumerate(res.entries):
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
        self.sync_access_state()

    def navigate_to(self, rel_dir: str) -> None:
        self._current_rel = rel_dir
        self.refresh()

    def _go_up(self) -> None:
        if not self._current_rel:
            return
        parent = Path(self._current_rel).parent
        self._current_rel = "" if str(parent) == "." else parent.as_posix()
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

    def _on_unlock_clicked(self) -> None:
        if self.access_session.has(Level.SYSTEM):
            self.access_session.lock()
            self._unlocked_system_id = ""
            self.sync_access_state()
            return

        sys_id = self._current_system_id()
        if not sys_id:
            QMessageBox.warning(
                self,
                APP_NAME,
                "SYSTEM_ID is not set in .env. Set SYSTEM_ID before unlocking Downloads deletion.",
            )
            return

        code, ok = QInputDialog.getText(
            self,
            f"{APP_NAME} - Unlock Downloads Deletion",
            f"Enter System Access Key for {sys_id}:",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return
        if not self.access_session.unlock(Level.SYSTEM, code, system_id=sys_id):
            QMessageBox.warning(
                self,
                APP_NAME,
                f"Invalid System Access Key for {sys_id}.",
            )
            self.sync_access_state(sys_id)
            return
        self._unlocked_system_id = sys_id
        self.sync_access_state(sys_id)

    def _on_delete_clicked(self) -> None:
        selected = self._selected_entries()
        if not selected:
            return
        sys_id = self._current_system_id()
        if not self.access_session.has(Level.SYSTEM):
            QMessageBox.warning(self, APP_NAME, "Unlock Downloads with the System Access Key first.")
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
