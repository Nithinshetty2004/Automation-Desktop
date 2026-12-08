import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QDate, QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDateEdit, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..core.applog import LogEntry
from ..core.deeds_service import DeedFilter, DeedRecord, DeedsService, DeedsSnapshot
from ..core.paths import APP_NAME
from .dialogs.deed_logs_dialog import DeedLogsDialog


class _DeedsLoadWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: DeedsService):
        super().__init__()
        self.service = service

    def run(self) -> None:
        self.finished.emit(self.service.load())


class DeedsTab(QWidget):
    """Deeds processing history tab backed by processing_report.csv and centralized logs."""

    def __init__(self, deeds_service: DeedsService):
        super().__init__()
        self.deeds_service = deeds_service
        self._snapshot = DeedsSnapshot()
        self._displayed_records: list[DeedRecord] = []
        self._last_sig: tuple[bool, int, int] = (False, 0, 0)
        self._loading = False
        self._threads: list[tuple[QThread, QObject]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        # Search & filter card
        filter_card = QFrame(objectName="card")
        fc_layout = QVBoxLayout(filter_card)
        fc_layout.setContentsMargins(14, 12, 14, 12)
        fc_layout.setSpacing(8)

        row1 = QHBoxLayout()
        self.search_deed = QLineEdit()
        self.search_deed.setPlaceholderText("Search deed number...")
        self.search_volume = QLineEdit()
        self.search_volume.setPlaceholderText("Search volume...")
        self.status_combo = QComboBox()
        self.status_combo.addItem("All")
        self.type_combo = QComboBox()
        self.type_combo.addItems(["All", "deed", "volume"])
        self.btn_refresh = QPushButton("Refresh")
        self.btn_show_logs = QPushButton("Show Logs", objectName="primary")
        self.btn_show_logs.setEnabled(False)

        row1.addWidget(QLabel("Deed:"))
        row1.addWidget(self.search_deed, 1)
        row1.addWidget(QLabel("Volume:"))
        row1.addWidget(self.search_volume, 2)
        row1.addWidget(QLabel("Status:"))
        row1.addWidget(self.status_combo)
        row1.addWidget(QLabel("Type:"))
        row1.addWidget(self.type_combo)
        row1.addWidget(self.btn_refresh)
        row1.addWidget(self.btn_show_logs)
        fc_layout.addLayout(row1)

        row2 = QHBoxLayout()
        self.chk_dates = QCheckBox("Filter by date range:")
        self.date_start = QDateEdit(QDate.currentDate().addDays(-7))
        self.date_start.setCalendarPopup(True)
        self.date_start.setDisplayFormat("yyyy-MM-dd")
        self.date_end = QDateEdit(QDate.currentDate())
        self.date_end.setCalendarPopup(True)
        self.date_end.setDisplayFormat("yyyy-MM-dd")
        self.date_start.setEnabled(False)
        self.date_end.setEnabled(False)
        self.btn_clear = QPushButton("Clear Filters", objectName="small")

        row2.addWidget(self.chk_dates)
        row2.addWidget(QLabel("From:"))
        row2.addWidget(self.date_start)
        row2.addWidget(QLabel("To:"))
        row2.addWidget(self.date_end)
        row2.addWidget(self.btn_clear)
        row2.addStretch(1)
        fc_layout.addLayout(row2)
        root.addWidget(filter_card)

        # Counts & warning strip
        stats_row = QHBoxLayout()
        self.lbl_total = QLabel("Records: 0", objectName="value")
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

        # Table
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels([
            "Type", "Volume", "Deed Number", "Status", "Detail", "Updated Time"
        ])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setDefaultSectionSize(26)
        dhdr = self.table.horizontalHeader()
        dhdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        dhdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 75), (1, 170), (2, 100), (3, 115), (5, 165)):
            self.table.setColumnWidth(col, width)
        root.addWidget(self.table, 1)

        # Signals
        self.search_deed.textChanged.connect(self.apply_filters)
        self.search_volume.textChanged.connect(self.apply_filters)
        self.status_combo.currentIndexChanged.connect(self.apply_filters)
        self.type_combo.currentIndexChanged.connect(self.apply_filters)
        self.chk_dates.toggled.connect(self._on_date_toggle)
        self.date_start.dateChanged.connect(self.apply_filters)
        self.date_end.dateChanged.connect(self.apply_filters)
        self.btn_clear.clicked.connect(self._clear_filters)
        self.btn_refresh.clicked.connect(self.refresh_async)
        self.btn_show_logs.clicked.connect(self._open_selected_logs)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self._open_selected_logs())

        self.refresh_sync()

    def _on_date_toggle(self, checked: bool) -> None:
        self.date_start.setEnabled(checked)
        self.date_end.setEnabled(checked)
        self.apply_filters()

    def _clear_filters(self) -> None:
        self.search_deed.clear()
        self.search_volume.clear()
        self.status_combo.setCurrentIndex(0)
        self.type_combo.setCurrentIndex(0)
        self.chk_dates.setChecked(False)
        self.apply_filters()

    def _on_selection_changed(self) -> None:
        self.btn_show_logs.setEnabled(self.selected_record() is not None)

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

        cur_status = self.status_combo.currentText()
        self.status_combo.blockSignals(True)
        self.status_combo.clear()
        self.status_combo.addItem("All")
        for st in snap.statuses:
            self.status_combo.addItem(st)
        idx = self.status_combo.findText(cur_status)
        if idx >= 0:
            self.status_combo.setCurrentIndex(idx)
        self.status_combo.blockSignals(False)

        self.apply_filters()

    def current_filter(self) -> DeedFilter:
        start_d = self.date_start.date().toPython() if self.chk_dates.isChecked() else None
        end_d = self.date_end.date().toPython() if self.chk_dates.isChecked() else None
        return DeedFilter(
            deed_search=self.search_deed.text(),
            volume_search=self.search_volume.text(),
            status=self.status_combo.currentText(),
            record_type=self.type_combo.currentText(),
            start_date=start_d,
            end_date=end_d,
        )

    def apply_filters(self) -> None:
        filtered = self.deeds_service.filter_records(self._snapshot.records, self.current_filter())
        self._displayed_records = filtered.records

        self.lbl_total.setText(f"Showing {filtered.total_count} of {self._snapshot.total_count} record(s)")
        counts_txt = ", ".join(f"{k}: {v}" for k, v in sorted(filtered.status_counts.items())) or "none"
        self.lbl_counts.setText(f"By status: {counts_txt}")

        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(filtered.records))
        for r, rec in enumerate(filtered.records):
            vals = [
                rec.record_type,
                rec.volume_signature,
                rec.deed_no,
                rec.status,
                rec.detail,
                rec.updated_at,
            ]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setToolTip(val)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, rec)
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(was_sorting)
        self._on_selection_changed()
