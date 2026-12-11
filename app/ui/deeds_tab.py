from __future__ import annotations

from PySide6.QtCore import QDate, QObject, Qt, QThread, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..core.deeds_service import DeedFilter, DeedRecord, DeedsService, DeedsSnapshot
from ..core.paths import APP_NAME
from .components import ActionButton, DataTable, EmptyState, LoadingIndicator
from .dialogs.deed_logs_dialog import DeedLogsDialog
from .theme.tokens import ERROR, INFO, SUCCESS, TEXT_SECONDARY, WARNING

READABLE_STATUS = {
    "submitted": "Success",
    "success": "Success",
    "needs_review": "Needs Review",
    "extraction_failed": "Extraction Failed",
    "failed": "Failed",
    "error": "Failed",
    "in_progress": "Processing",
    "processing": "Processing",
    "pending": "Pending",
}

STATUS_COLORS = {
    "Success": SUCCESS,
    "Needs Review": WARNING,
    "Extraction Failed": ERROR,
    "Failed": ERROR,
    "Processing": INFO,
    "Pending": TEXT_SECONDARY,
}


class _DeedsLoadWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: DeedsService):
        super().__init__()
        self.service = service

    def run(self) -> None:
        self.finished.emit(self.service.load())


class DeedDetailsDialog(QDialog):
    def __init__(self, rec: DeedRecord, on_open_logs=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} - Deed Details")
        self.resize(520, 320)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        card = QFrame(objectName="card")
        grid = QGridLayout(card)
        grid.setContentsMargins(16, 14, 16, 14)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(8)
        status_disp = READABLE_STATUS.get(rec.status.lower(), rec.status or "-")
        fields = [
            ("Type", rec.record_type or "-"),
            ("Volume", rec.volume_signature or "-"),
            ("Deed Number", rec.deed_no or "-"),
            ("Status", f"{status_disp} ({rec.status})" if status_disp != rec.status else status_disp),
            ("Detail", rec.detail or "-"),
            ("Updated Time", rec.updated_at or "-"),
        ]
        for idx, (label_txt, val_txt) in enumerate(fields):
            k = QLabel(label_txt, objectName="key")
            v = QLabel(val_txt, objectName="value")
            v.setWordWrap(True)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(k, idx, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, idx, 1)
        grid.setColumnStretch(1, 1)
        root.addWidget(card, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        if on_open_logs:
            btn_logs = ActionButton("View Logs", "primary", "logs", parent=self)
            btn_logs.clicked.connect(lambda: (self.accept(), on_open_logs()))
            row.addWidget(btn_logs)
        btn_close = ActionButton("Close", "secondary", parent=self)
        btn_close.clicked.connect(self.accept)
        row.addWidget(btn_close)
        root.addLayout(row)


class DeedsTab(QWidget):
    """Deeds processing history page backed by processing_report.csv and centralized logs."""

    def __init__(self, deeds_service: DeedsService, page_size: int = 50):
        super().__init__()
        self.deeds_service = deeds_service
        self._snapshot = DeedsSnapshot()
        self._filtered_records: list[DeedRecord] = []
        self._displayed_records: list[DeedRecord] = []
        self._last_sig: tuple[bool, int, int] = (False, 0, 0)
        self._loading = False
        self._page = 1
        self._page_size = max(25, int(page_size))
        self._threads: list[tuple[QThread, QObject]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        # Search & filter card
        filter_card = QFrame(objectName="card")
        fc_layout = QVBoxLayout(filter_card)
        fc_layout.setContentsMargins(16, 14, 16, 14)
        fc_layout.setSpacing(10)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.search_deed = QLineEdit()
        self.search_deed.setPlaceholderText("Search deed number...")
        self.search_deed.setMinimumWidth(165)
        self.search_deed.setClearButtonEnabled(True)
        self.search_volume = QLineEdit()
        self.search_volume.setPlaceholderText("Search volume...")
        self.search_volume.setMinimumWidth(180)
        self.search_volume.setClearButtonEnabled(True)
        self.status_combo = QComboBox()
        self.status_combo.setMinimumWidth(120)
        self.status_combo.addItem("All", "")
        self.type_combo = QComboBox()
        self.type_combo.setMinimumWidth(95)
        self.type_combo.addItems(["All", "deed", "volume"])
        self.btn_refresh = ActionButton("Refresh", "secondary", "updates", parent=self)
        self.btn_details = ActionButton("Details", "secondary", "info", parent=self)
        self.btn_details.setEnabled(False)
        self.btn_show_logs = ActionButton("View Logs", "primary", "logs", parent=self)
        self.btn_show_logs.setEnabled(False)

        row1.addWidget(QLabel("Deed:", objectName="key"))
        row1.addWidget(self.search_deed, 1)
        row1.addWidget(QLabel("Volume:", objectName="key"))
        row1.addWidget(self.search_volume, 2)
        row1.addWidget(QLabel("Status:", objectName="key"))
        row1.addWidget(self.status_combo)
        row1.addWidget(QLabel("Type:", objectName="key"))
        row1.addWidget(self.type_combo)
        row1.addWidget(self.btn_refresh)
        fc_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.chk_dates = QCheckBox("Date range")
        self.date_start = QDateEdit(QDate.currentDate().addDays(-7))
        self.date_start.setCalendarPopup(True)
        self.date_start.setDisplayFormat("yyyy-MM-dd")
        self.date_end = QDateEdit(QDate.currentDate())
        self.date_end.setCalendarPopup(True)
        self.date_end.setDisplayFormat("yyyy-MM-dd")
        self.date_start.setEnabled(False)
        self.date_end.setEnabled(False)
        self.btn_clear = ActionButton("Clear Filters", "small", parent=self)

        row2.addWidget(self.chk_dates)
        row2.addWidget(QLabel("From:", objectName="key"))
        row2.addWidget(self.date_start)
        row2.addWidget(QLabel("To:", objectName="key"))
        row2.addWidget(self.date_end)
        row2.addWidget(self.btn_clear)
        row2.addStretch(1)
        row2.addWidget(self.btn_details)
        row2.addWidget(self.btn_show_logs)
        fc_layout.addLayout(row2)
        root.addWidget(filter_card)

        self.loading_bar = LoadingIndicator("Loading deed processing history...")
        root.addWidget(self.loading_bar)

        # Counts & warning strip
        stats_row = QHBoxLayout()
        self.lbl_total = QLabel("Showing 0 of 0 record(s)", objectName="value")
        self.lbl_counts = QLabel("", objectName="muted")
        self.lbl_counts.setWordWrap(True)
        stats_row.addWidget(self.lbl_total)
        stats_row.addSpacing(16)
        stats_row.addWidget(self.lbl_counts, 1)
        root.addLayout(stats_row)

        self.lbl_warning = QLabel("", objectName="error")
        self.lbl_warning.setWordWrap(True)
        self.lbl_warning.hide()
        root.addWidget(self.lbl_warning)

        # Table + Empty State
        self.table = DataTable([
            "Type", "Volume", "Deed Number", "Status", "Detail", "Updated Time",
        ])
        dhdr = self.table.horizontalHeader()
        dhdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 80), (1, 175), (2, 105), (3, 125), (5, 165)):
            self.table.setColumnWidth(col, width)
        root.addWidget(self.table, 1)

        self.empty_state = EmptyState(
            "No matching deed records",
            "No deeds match your current filters or processing_report.csv has not recorded any entries yet.",
            "deeds",
            action_text="Clear Filters",
            on_action=self._clear_filters,
        )
        self.empty_state.hide()
        root.addWidget(self.empty_state, 1)

        # Pagination footer
        pag_row = QHBoxLayout()
        pag_row.setSpacing(8)
        self.page_size_combo = QComboBox()
        for sz in (25, 50, 100, 200):
            self.page_size_combo.addItem(f"{sz} / page", sz)
        idx_sz = self.page_size_combo.findData(self._page_size)
        if idx_sz >= 0:
            self.page_size_combo.setCurrentIndex(idx_sz)
        self.btn_prev = ActionButton("Previous", "small", "chevron-left", parent=self)
        self.lbl_page = QLabel("Page 1 of 1", objectName="muted")
        self.btn_next = ActionButton("Next", "small", "chevron-right", parent=self)
        pag_row.addWidget(QLabel("Rows:", objectName="muted"))
        pag_row.addWidget(self.page_size_combo)
        pag_row.addStretch(1)
        pag_row.addWidget(self.btn_prev)
        pag_row.addWidget(self.lbl_page)
        pag_row.addWidget(self.btn_next)
        root.addLayout(pag_row)

        # Signals
        self.search_deed.textChanged.connect(self._reset_page_and_filter)
        self.search_volume.textChanged.connect(self._reset_page_and_filter)
        self.status_combo.currentIndexChanged.connect(self._reset_page_and_filter)
        self.type_combo.currentIndexChanged.connect(self._reset_page_and_filter)
        self.chk_dates.toggled.connect(self._on_date_toggle)
        self.date_start.dateChanged.connect(self._reset_page_and_filter)
        self.date_end.dateChanged.connect(self._reset_page_and_filter)
        self.btn_clear.clicked.connect(self._clear_filters)
        self.btn_refresh.clicked.connect(self.refresh_async)
        self.btn_details.clicked.connect(self._open_selected_details)
        self.btn_show_logs.clicked.connect(self._open_selected_logs)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self._open_selected_logs())
        self.page_size_combo.currentIndexChanged.connect(self._on_page_size_changed)
        self.btn_prev.clicked.connect(lambda: self._go_page(self._page - 1))
        self.btn_next.clicked.connect(lambda: self._go_page(self._page + 1))

        self.refresh_sync()

    def set_default_page_size(self, page_size: int) -> None:
        idx = self.page_size_combo.findData(int(page_size))
        if idx >= 0 and self.page_size_combo.currentIndex() != idx:
            self.page_size_combo.setCurrentIndex(idx)

    def _on_page_size_changed(self) -> None:
        val = self.page_size_combo.currentData()
        if isinstance(val, int):
            self._page_size = val
            self._page = 1
            self.apply_filters()

    def _go_page(self, target: int) -> None:
        self._page = max(1, target)
        self._render_current_page()

    def _reset_page_and_filter(self) -> None:
        self._page = 1
        self.apply_filters()

    def _on_date_toggle(self, checked: bool) -> None:
        self.date_start.setEnabled(checked)
        self.date_end.setEnabled(checked)
        self._reset_page_and_filter()

    def _clear_filters(self) -> None:
        self.search_deed.clear()
        self.search_volume.clear()
        self.status_combo.setCurrentIndex(0)
        self.type_combo.setCurrentIndex(0)
        self.chk_dates.setChecked(False)
        self._page = 1
        self.apply_filters()

    def _on_selection_changed(self) -> None:
        has = self.selected_record() is not None
        self.btn_show_logs.setEnabled(has)
        self.btn_details.setEnabled(has)

    def selected_record(self) -> DeedRecord | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        rec = item.data(Qt.ItemDataRole.UserRole)
        return rec if isinstance(rec, DeedRecord) else None

    def _open_selected_logs(self) -> None:
        rec = self.selected_record()
        if rec is None:
            return
        dlg = DeedLogsDialog(self.deeds_service, rec, parent=self)
        dlg.exec()

    def _open_selected_details(self) -> None:
        rec = self.selected_record()
        if rec is None:
            return
        dlg = DeedDetailsDialog(rec, on_open_logs=lambda r=rec: DeedLogsDialog(self.deeds_service, r, parent=self).exec(), parent=self)
        dlg.exec()

    def refresh_sync(self) -> None:
        snap = self.deeds_service.load()
        self._apply_snapshot(snap)

    def poll_changes(self) -> None:
        sig = self.deeds_service.report_signature()
        if sig != self._last_sig and not self._loading:
            self.refresh_async()

    def refresh_async(self) -> None:
        if self._loading:
            return
        self._loading = True
        self.btn_refresh.setEnabled(False)
        self.loading_bar.start("Refreshing deed records...")
        thread = QThread(self)
        worker = _DeedsLoadWorker(self.deeds_service)
        worker.moveToThread(thread)
        pair = (thread, worker)
        self._threads.append(pair)

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_deeds_loaded, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object)
    def _on_deeds_loaded(self, snap: DeedsSnapshot) -> None:
        self._loading = False
        self.btn_refresh.setEnabled(True)
        self.loading_bar.stop()
        self._apply_snapshot(snap)
        for t, _w in self._threads:
            if t.isRunning():
                t.quit()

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

    def _apply_snapshot(self, snap: DeedsSnapshot) -> None:
        self._snapshot = snap
        self._last_sig = snap.signature
        if snap.warning:
            self.lbl_warning.setText(snap.warning)
            self.lbl_warning.show()
        else:
            self.lbl_warning.hide()

        cur_data = self.status_combo.currentData()
        self.status_combo.blockSignals(True)
        self.status_combo.clear()
        self.status_combo.addItem("All", "")
        for st in snap.statuses:
            readable = READABLE_STATUS.get(st.lower(), st)
            label = f"{readable} ({st})" if readable.lower() != st.lower() else readable
            self.status_combo.addItem(label, st)
        idx = self.status_combo.findData(cur_data)
        if idx >= 0:
            self.status_combo.setCurrentIndex(idx)
        self.status_combo.blockSignals(False)

        self.apply_filters()

    def current_filter(self) -> DeedFilter:
        start_d = self.date_start.date().toPython() if self.chk_dates.isChecked() else None
        end_d = self.date_end.date().toPython() if self.chk_dates.isChecked() else None
        raw_status = self.status_combo.currentData() or ""
        if not raw_status and self.status_combo.currentText() != "All":
            raw_status = self.status_combo.currentText()
        return DeedFilter(
            deed_search=self.search_deed.text(),
            volume_search=self.search_volume.text(),
            status=raw_status or "All",
            record_type=self.type_combo.currentText(),
            start_date=start_d,
            end_date=end_d,
        )

    def apply_filters(self) -> None:
        filtered = self.deeds_service.filter_records(self._snapshot.records, self.current_filter())
        self._filtered_records = filtered.records

        self.lbl_total.setText(f"Showing {filtered.total_count} of {self._snapshot.total_count} record(s)")
        counts_txt = ", ".join(
            f"{READABLE_STATUS.get(k.lower(), k)}: {v}" for k, v in sorted(filtered.status_counts.items())
        ) or "none"
        self.lbl_counts.setText(f"By status: {counts_txt}")
        self._render_current_page()

    def _render_current_page(self) -> None:
        total = len(self._filtered_records)
        if total == 0:
            self.table.setRowCount(0)
            self.table.hide()
            self.empty_state.show()
            self.lbl_page.setText("Page 1 of 1")
            self.btn_prev.setEnabled(False)
            self.btn_next.setEnabled(False)
            self._displayed_records = []
            self._on_selection_changed()
            return

        self.empty_state.hide()
        self.table.show()
        total_pages = max(1, (total + self._page_size - 1) // self._page_size)
        self._page = max(1, min(self._page, total_pages))
        start = (self._page - 1) * self._page_size
        page_rows = self._filtered_records[start:start + self._page_size]
        self._displayed_records = page_rows

        self.lbl_page.setText(f"Page {self._page} of {total_pages}")
        self.btn_prev.setEnabled(self._page > 1)
        self.btn_next.setEnabled(self._page < total_pages)

        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(page_rows))
        for r, rec in enumerate(page_rows):
            readable_status = READABLE_STATUS.get(rec.status.lower(), rec.status)
            vals = [
                rec.record_type,
                rec.volume_signature,
                rec.deed_no,
                readable_status,
                rec.detail,
                rec.updated_at,
            ]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setToolTip(f"{rec.status}: {val}" if c == 3 and readable_status != rec.status else val)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, rec)
                elif c == 3:
                    col_hex = STATUS_COLORS.get(readable_status)
                    if col_hex:
                        item.setForeground(QColor(col_hex))
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(was_sorting)
        self._on_selection_changed()
