from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDate, QObject, Qt, QThread, QTime, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDateEdit, QFileDialog, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout,
    QWidget,
)

from ..core.applog import LogEntry, LogQuery, LogService, SEVERITIES
from ..core.log_export import default_export_filename, export_logs
from ..core.paths import APP_NAME


MAX_DISPLAY_ROWS = 1000


class _LogQueryWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: LogService, query: LogQuery):
        super().__init__()
        self.service = service
        self.query = query

    def run(self) -> None:
        all_matches = self.service.query(self.query)
        self.finished.emit((all_matches[:MAX_DISPLAY_ROWS], len(all_matches)))


class _LogExportWorker(QObject):
    finished = Signal(object, str)

    def __init__(self, service: LogService, query: LogQuery, dest: Path, fmt: str):
        super().__init__()
        self.service = service
        self.query = query
        self.dest = dest
        self.fmt = fmt

    def run(self) -> None:
        try:
            entries = self.service.query(self.query)
            res = export_logs(entries, self.dest, fmt=self.fmt)
            self.finished.emit(res, "")
        except Exception as exc:
            self.finished.emit(None, str(exc))


class LogViewerWidget(QWidget):
    """Filterable centralized log viewer and CSV/JSONL exporter."""

    def __init__(self, log_service: LogService):
        super().__init__()
        self.log_service = log_service
        self._entries: list[LogEntry] = []
        self._busy = False
        self._threads: list[tuple[QThread, QObject]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(10)

        card = QFrame(objectName="card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(8)

        today = QDate.currentDate()
        self.start_date = QDateEdit(today.addDays(-3))
        self.start_date.setCalendarPopup(True)
        self.start_date.setDisplayFormat("yyyy-MM-dd")
        self.start_time = QTimeEdit(QTime(0, 0, 0))
        self.start_time.setDisplayFormat("HH:mm:ss")

        self.end_date = QDateEdit(today)
        self.end_date.setCalendarPopup(True)
        self.end_date.setDisplayFormat("yyyy-MM-dd")
        self.end_time = QTimeEdit(QTime(23, 59, 59))
        self.end_time.setDisplayFormat("HH:mm:ss")

        self.severity_combo = QComboBox()
        self.severity_combo.addItems(["All", "WARNING+", "ERROR+", *SEVERITIES])
        self.severity_combo.setMinimumWidth(120)

        self.system_edit = QLineEdit()
        self.system_edit.setPlaceholderText("SYSTEM_ID")
        self.run_edit = QLineEdit()
        self.run_edit.setPlaceholderText("RUN_ID")
        self.volume_edit = QLineEdit()
        self.volume_edit.setPlaceholderText("Volume")
        self.deed_edit = QLineEdit()
        self.deed_edit.setPlaceholderText("Deed No.")

        self.btn_filter = QPushButton("Apply Filters", objectName="primary")
        self.btn_export_csv = QPushButton("Export CSV...")
        self.btn_export_jsonl = QPushButton("Export JSONL...")

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(QLabel("Start:"))
        row1.addWidget(self.start_date)
        row1.addWidget(self.start_time)
        row1.addSpacing(14)
        row1.addWidget(QLabel("End:"))
        row1.addWidget(self.end_date)
        row1.addWidget(self.end_time)
        row1.addSpacing(14)
        row1.addWidget(QLabel("Severity:"))
        row1.addWidget(self.severity_combo)
        row1.addStretch(1)
        card_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel("System ID:"))
        row2.addWidget(self.system_edit, 1)
        row2.addSpacing(8)
        row2.addWidget(QLabel("Run ID:"))
        row2.addWidget(self.run_edit, 1)
        row2.addSpacing(8)
        row2.addWidget(QLabel("Volume:"))
        row2.addWidget(self.volume_edit, 1)
        row2.addSpacing(8)
        row2.addWidget(QLabel("Deed No.:"))
        row2.addWidget(self.deed_edit, 1)
        card_layout.addLayout(row2)

        actions = QHBoxLayout()
        self.lbl_count = QLabel("0 entries", objectName="muted")
        actions.addWidget(self.lbl_count, 1)
        actions.addWidget(self.btn_filter)
        actions.addWidget(self.btn_export_csv)
        actions.addWidget(self.btn_export_jsonl)
        card_layout.addLayout(actions)
        root.addWidget(card)

        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels([
            "Timestamp", "Level", "Category", "System ID", "Run ID", "Volume", "Deed", "Step", "Message"
        ])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setDefaultSectionSize(26)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        for col, width in enumerate((185, 75, 85, 85, 120, 155, 70, 140)):
            self.table.setColumnWidth(col, width)
        root.addWidget(self.table, 1)

        self.btn_filter.clicked.connect(self.refresh_async)
        self.btn_export_csv.clicked.connect(lambda: self.export_async("csv"))
        self.btn_export_jsonl.clicked.connect(lambda: self.export_async("jsonl"))

        QTimer.singleShot(50, self.refresh_async)

    def build_query(self) -> LogQuery:
        tz = datetime.now().astimezone().tzinfo
        start_dt = datetime.combine(
            self.start_date.date().toPython(),
            self.start_time.time().toPython(),
            tzinfo=tz,
        )
        end_dt = datetime.combine(
            self.end_date.date().toPython(),
            self.end_time.time().toPython(),
            tzinfo=tz,
        )
        sev = self.severity_combo.currentText()
        min_level = None
        levels = None
        if sev == "WARNING+":
            min_level = "WARNING"
        elif sev == "ERROR+":
            min_level = "ERROR"
        elif sev != "All":
            levels = {sev}

        return LogQuery(
            start_dt=start_dt,
            end_dt=end_dt,
            min_level=min_level,
            levels=levels,
            system_id=self.system_edit.text(),
            run_id=self.run_edit.text(),
            volume=self.volume_edit.text(),
            deed=self.deed_edit.text(),
            newest_first=True,
        )

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for b in (self.btn_filter, self.btn_export_csv, self.btn_export_jsonl):
            b.setEnabled(not busy)

    def refresh_sync(self) -> None:
        all_matches = self.log_service.query(self.build_query())
        self._populate(all_matches[:MAX_DISPLAY_ROWS], total_count=len(all_matches))

    def refresh_async(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.lbl_count.setText("Loading centralized logs...")
        thread = QThread(self)
        worker = _LogQueryWorker(self.log_service, self.build_query())
        worker.moveToThread(thread)
        pair = (thread, worker)
        self._threads.append(pair)

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_logs_queried, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object)
    def _on_logs_queried(self, payload) -> None:
        shown, total = payload
        self._set_busy(False)
        self._populate(shown, total_count=total)
        for t, w in self._threads:
            if isinstance(w, _LogQueryWorker) and t.isRunning():
                t.quit()

    def _populate(self, entries: list[LogEntry], total_count: int | None = None) -> None:
        self._entries = entries
        total = total_count if total_count is not None else len(entries)
        if total > len(entries):
            self.lbl_count.setText(
                f"Showing newest {len(entries)} of {total} matching log entries (Export includes all {total})"
            )
        else:
            self.lbl_count.setText(f"{total} matching log entry(s)")

        was_sorting = self.table.isSortingEnabled()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(entries))
        for r, e in enumerate(entries):
            vals = [
                e.timestamp, e.level, e.category, e.system_id, e.run_id,
                e.volume, e.deed, e.step, e.message,
            ]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setToolTip(val)
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(was_sorting)

    def export_async(self, fmt: str, dest_override: Path | None = None) -> None:
        if self._busy:
            return
        query = self.build_query()
        if dest_override is None:
            suggested = default_export_filename(query.start_dt, query.end_dt, fmt)
            ext_filter = "CSV Files (*.csv)" if fmt == "csv" else "JSON Lines (*.jsonl)"
            chosen, _ = QFileDialog.getSaveFileName(self, f"Export Logs ({fmt.upper()})", suggested, ext_filter)
            if not chosen:
                return
            dest = Path(chosen)
        else:
            dest = Path(dest_override)

        self._export_silent = dest_override is not None
        self._set_busy(True)
        self.lbl_count.setText(f"Exporting logs to {dest.name}...")
        thread = QThread(self)
        worker = _LogExportWorker(self.log_service, query, dest, fmt)
        worker.moveToThread(thread)
        pair = (thread, worker)
        self._threads.append(pair)

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_logs_exported, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object, str)
    def _on_logs_exported(self, res, err: str) -> None:
        self._set_busy(False)
        for t, w in self._threads:
            if isinstance(w, _LogExportWorker) and t.isRunning():
                t.quit()
        if err:
            self.lbl_count.setText(f"Export failed: {err}")
            QMessageBox.warning(self, APP_NAME, f"Export failed: {err}")
            return
        self.lbl_count.setText(f"Exported {res.count} log entry(s) to {res.path.name}")
        if not getattr(self, "_export_silent", False):
            msg = (
                f"Exported {res.count} log entry(s) to:\n{res.path}"
                if res.count > 0
                else f"No matching entries found; created empty export at:\n{res.path}"
            )
            QMessageBox.information(self, APP_NAME, msg)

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
