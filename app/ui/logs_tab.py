from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QDate, QObject, Qt, QThread, QTime, QTimer, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox, QDateEdit, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QSplitter,
    QTableWidgetItem, QTimeEdit, QVBoxLayout, QWidget,
)

from ..core.applog import LogEntry, LogQuery, LogService, SEVERITIES
from ..core.log_export import default_export_filename, export_logs
from ..core.paths import APP_NAME
from .components import ActionButton, DataTable, EmptyState, LoadingIndicator, SearchField
from .theme.tokens import ERROR, INFO, TEXT_SECONDARY, WARNING

MAX_DISPLAY_ROWS = 1000

_LEVEL_COLORS = {
    "CRITICAL": ERROR,
    "ERROR": ERROR,
    "WARNING": WARNING,
    "INFO": INFO,
    "DEBUG": TEXT_SECONDARY,
}


class _LogQueryWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: LogService, query: LogQuery, search_text: str):
        super().__init__()
        self.service = service
        self.query = query
        self.search_text = search_text.strip().lower()

    def run(self) -> None:
        all_matches = self.service.query(self.query)
        if self.search_text:
            term = self.search_text
            all_matches = [
                e for e in all_matches
                if term in (e.message or "").lower()
                or term in (e.step or "").lower()
                or term in (e.volume or "").lower()
                or term in (e.deed or "").lower()
                or term in (e.run_id or "").lower()
            ]
        self.finished.emit((all_matches[:MAX_DISPLAY_ROWS], len(all_matches)))


class _LogExportWorker(QObject):
    finished = Signal(object, str)

    def __init__(self, service: LogService, query: LogQuery, dest: Path, fmt: str, search_text: str = ""):
        super().__init__()
        self.service = service
        self.query = query
        self.dest = dest
        self.fmt = fmt
        self.search_text = search_text.strip().lower()

    def run(self) -> None:
        try:
            entries = self.service.query(self.query)
            if self.search_text:
                term = self.search_text
                entries = [
                    e for e in entries
                    if term in (e.message or "").lower()
                    or term in (e.step or "").lower()
                    or term in (e.volume or "").lower()
                    or term in (e.deed or "").lower()
                ]
            res = export_logs(entries, self.dest, fmt=self.fmt)
            self.finished.emit(res, "")
        except Exception as exc:
            self.finished.emit(None, str(exc))


class LogViewerWidget(QWidget):
    """Filterable centralized JSONL log explorer with detail inspector and CSV/JSONL export."""

    def __init__(self, log_service: LogService, on_toast=None):
        super().__init__()
        self.log_service = log_service
        self.on_toast = on_toast
        self._entries: list[LogEntry] = []
        self._busy = False
        self._last_exported_count: int | None = None
        self._threads: list[tuple[QThread, QObject]] = []
        self._initial_query_started = False

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        card = QFrame(objectName="card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 14, 16, 14)
        card_layout.setSpacing(10)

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
        self.search_edit = SearchField("Search log messages or steps...")

        self.btn_filter = ActionButton("Apply Filters", "primary", parent=self)
        self.btn_clear = ActionButton("Clear", "small", parent=self)
        self.btn_export_csv = ActionButton("Export CSV...", "secondary", parent=self)
        self.btn_export_jsonl = ActionButton("Export JSONL...", "secondary", parent=self)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("Start:", objectName="key"))
        row1.addWidget(self.start_date)
        row1.addWidget(self.start_time)
        row1.addSpacing(8)
        row1.addWidget(QLabel("End:", objectName="key"))
        row1.addWidget(self.end_date)
        row1.addWidget(self.end_time)
        row1.addSpacing(8)
        row1.addWidget(QLabel("Severity:", objectName="key"))
        row1.addWidget(self.severity_combo)
        row1.addStretch(1)
        card_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(QLabel("System:", objectName="key"))
        row2.addWidget(self.system_edit, 1)
        row2.addWidget(QLabel("Run:", objectName="key"))
        row2.addWidget(self.run_edit, 1)
        row2.addWidget(QLabel("Volume:", objectName="key"))
        row2.addWidget(self.volume_edit, 1)
        row2.addWidget(QLabel("Deed:", objectName="key"))
        row2.addWidget(self.deed_edit, 1)
        card_layout.addLayout(row2)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addWidget(self.search_edit, 2)
        actions.addWidget(self.btn_filter)
        actions.addWidget(self.btn_clear)
        actions.addWidget(self.btn_export_csv)
        actions.addWidget(self.btn_export_jsonl)
        card_layout.addLayout(actions)
        root.addWidget(card)

        self.loading_bar = LoadingIndicator("Querying centralized logs...")
        root.addWidget(self.loading_bar)

        meta_row = QHBoxLayout()
        self.lbl_count = QLabel("0 matching log entry(s)", objectName="value")
        self.lbl_meta = QLabel("", objectName="muted")
        self.lbl_meta.setWordWrap(True)
        meta_row.addWidget(self.lbl_count)
        meta_row.addSpacing(14)
        meta_row.addWidget(self.lbl_meta, 1)
        root.addLayout(meta_row)

        splitter = QSplitter(Qt.Orientation.Vertical)
        table_container = QWidget()
        tc_l = QVBoxLayout(table_container)
        tc_l.setContentsMargins(0, 0, 0, 0)

        self.table = DataTable([
            "Timestamp", "Level", "Category", "System ID", "Run ID", "Volume", "Deed", "Step", "Message",
        ])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        for col, width in enumerate((180, 75, 85, 85, 115, 145, 65, 135)):
            self.table.setColumnWidth(col, width)
        tc_l.addWidget(self.table, 1)

        self.empty_state = EmptyState(
            "No logs match your filters",
            "Adjust the time range, severity, or search text and click Apply Filters.",
            "logs",
            action_text="Clear Filters",
            on_action=self.clear_filters,
        )
        self.empty_state.hide()
        tc_l.addWidget(self.empty_state, 1)
        splitter.addWidget(table_container)

        detail_card = QFrame(objectName="card")
        dc_l = QVBoxLayout(detail_card)
        dc_l.setContentsMargins(14, 10, 14, 10)
        dc_l.setSpacing(4)
        dc_l.addWidget(QLabel("Log Entry Details", objectName="card_title"))
        self.detail_view = QPlainTextEdit()
        self.detail_view.setReadOnly(True)
        self.detail_view.setMaximumHeight(120)
        self.detail_view.setPlaceholderText("Select any log row above to inspect full details and message.")
        dc_l.addWidget(self.detail_view)
        splitter.addWidget(detail_card)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        self.btn_filter.clicked.connect(self.refresh_async)
        self.btn_clear.clicked.connect(self.clear_filters)
        self.btn_export_csv.clicked.connect(lambda: self.export_async("csv"))
        self.btn_export_jsonl.clicked.connect(lambda: self.export_async("jsonl"))
        self.table.itemSelectionChanged.connect(self._on_row_selected)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._initial_query_started:
            self._initial_query_started = True
            QTimer.singleShot(0, self.refresh_async)

    def clear_filters(self) -> None:
        self.system_edit.clear()
        self.run_edit.clear()
        self.volume_edit.clear()
        self.deed_edit.clear()
        self.search_edit.clear()
        self.severity_combo.setCurrentIndex(0)
        self.refresh_async()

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
        q = self.build_query()
        all_matches = self.log_service.query(q)
        term = self.search_edit.text().strip().lower()
        if term:
            all_matches = [
                e for e in all_matches
                if term in (e.message or "").lower()
                or term in (e.step or "").lower()
                or term in (e.volume or "").lower()
                or term in (e.deed or "").lower()
            ]
        self._populate(all_matches[:MAX_DISPLAY_ROWS], total_count=len(all_matches), query=q)

    def refresh_async(self) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.loading_bar.start("Querying centralized logs...")
        q = self.build_query()
        self._pending_query = q
        thread = QThread(self)
        worker = _LogQueryWorker(self.log_service, q, self.search_edit.text())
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
        self.loading_bar.stop()
        self._populate(shown, total_count=total, query=getattr(self, "_pending_query", None))
        for t, w in self._threads:
            if isinstance(w, _LogQueryWorker) and t.isRunning():
                t.quit()

    def _populate(self, entries: list[LogEntry], total_count: int | None = None, query: LogQuery | None = None) -> None:
        self._entries = entries
        total = total_count if total_count is not None else len(entries)
        if total > len(entries):
            self.lbl_count.setText(
                f"Showing newest {len(entries)} of {total} matching log entries"
            )
        else:
            self.lbl_count.setText(f"{total} matching log entry(s)")

        tz_name = datetime.now().astimezone().tzname() or "Local"
        if query and query.start_dt and query.end_dt:
            rng = f"{query.start_dt.strftime('%Y-%m-%d %H:%M')} -> {query.end_dt.strftime('%Y-%m-%d %H:%M')} ({tz_name})"
        else:
            rng = f"All dates ({tz_name})"
        exp_txt = f"  |  Last export: {self._last_exported_count} entry(s)" if self._last_exported_count is not None else ""
        self.lbl_meta.setText(f"Range: {rng}{exp_txt}")

        if not entries:
            self.table.setRowCount(0)
            self.table.hide()
            self.empty_state.show()
            self.detail_view.clear()
            return

        self.empty_state.hide()
        self.table.show()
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
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, e)
                elif c == 1 and e.level in _LEVEL_COLORS:
                    item.setForeground(QColor(_LEVEL_COLORS[e.level]))
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(was_sorting)

    def _on_row_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            self.detail_view.clear()
            return
        item = self.table.item(row, 0)
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, LogEntry):
            return
        lines = [
            f"Timestamp: {entry.timestamp}   |   Level: {entry.level}   |   Category: {entry.category}",
            f"System: {entry.system_id or '-'}   |   Run ID: {entry.run_id or '-'}   |   Volume: {entry.volume or '-'}   |   Deed: {entry.deed or '-'}   |   Step: {entry.step or '-'}",
            "",
            entry.message or "",
        ]
        self.detail_view.setPlainText("\n".join(lines))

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
        self.loading_bar.start(f"Exporting logs to {dest.name}...")
        thread = QThread(self)
        worker = _LogExportWorker(self.log_service, query, dest, fmt, self.search_edit.text())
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
        self.loading_bar.stop()
        for t, w in self._threads:
            if isinstance(w, _LogExportWorker) and t.isRunning():
                t.quit()
        if err:
            self.lbl_count.setText(f"Export failed: {err}")
            QMessageBox.warning(self, APP_NAME, f"Export failed: {err}")
            return
        self._last_exported_count = res.count
        self.lbl_count.setText(f"Exported {res.count} log entry(s) to {res.path.name}")
        if self.on_toast and not getattr(self, "_export_silent", False):
            self.on_toast("Logs Exported", f"Exported {res.count} entry(s) to {res.path.name}.", "success")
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
