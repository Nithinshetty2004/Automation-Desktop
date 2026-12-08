import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout,
)

from ...core.applog import LogEntry
from ...core.deeds_service import DeedRecord, DeedsService
from ...core.log_export import export_logs
from ...core.paths import APP_NAME


class _DeedLogsLoadWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: DeedsService, record: DeedRecord):
        super().__init__()
        self.service = service
        self.record = record

    def run(self) -> None:
        self.finished.emit(self.service.logs_for_record(self.record))


class DeedLogsDialog(QDialog):
    """Modal displaying centralized log entries for a selected deed or volume, with export & Explorer link."""

    def __init__(self, deeds_service: DeedsService, record: DeedRecord, parent=None):
        super().__init__(parent)
        self.deeds_service = deeds_service
        self.record = record
        self._entries: list[LogEntry] = []
        self._threads: list[tuple[QThread, QObject]] = []

        label = f"Deed {record.deed_no}" if record.deed_no else f"Volume {record.volume_signature}"
        self.setWindowTitle(f"{APP_NAME} - Logs for {label}")
        self.resize(940, 520)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        top = QHBoxLayout()
        self.lbl_summary = QLabel(
            f"<b>{label}</b> &nbsp;|&nbsp; Volume: {record.volume_signature or '-'} "
            f"&nbsp;|&nbsp; Status: {record.status}"
        )
        self.lbl_summary.setWordWrap(True)
        top.addWidget(self.lbl_summary, 1)

        self.btn_open_loc = QPushButton("Open Log File Location")
        self.btn_export_csv = QPushButton("Export CSV...")
        self.btn_export_jsonl = QPushButton("Export JSONL...")
        self.btn_open_loc.setEnabled(False)
        top.addWidget(self.btn_open_loc)
        top.addWidget(self.btn_export_csv)
        top.addWidget(self.btn_export_jsonl)
        root.addLayout(top)

        self.lbl_source = QLabel("Loading log entries...", objectName="muted")
        self.lbl_source.setWordWrap(True)
        root.addWidget(self.lbl_source)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels([
            "Timestamp", "Level", "Step", "Message", "Volume", "Deed", "System ID", "Run ID"
        ])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(26)
        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 185), (1, 75), (2, 135), (4, 155), (5, 70), (6, 80), (7, 115)):
            self.table.setColumnWidth(col, width)
        root.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)

        self.btn_open_loc.clicked.connect(self._open_log_location)
        self.btn_export_csv.clicked.connect(lambda: self._export("csv"))
        self.btn_export_jsonl.clicked.connect(lambda: self._export("jsonl"))
        self.table.itemSelectionChanged.connect(self._update_open_button)

        self._load_async()

    def _load_async(self) -> None:
        thread = QThread(self)
        worker = _DeedLogsLoadWorker(self.deeds_service, self.record)
        worker.moveToThread(thread)
        pair = (thread, worker)
        self._threads.append(pair)

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_logs_loaded, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object)
    def _on_logs_loaded(self, entries: list[LogEntry]) -> None:
        self._entries = entries
        self._populate(entries)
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

    def closeEvent(self, event):
        for t, _w in list(self._threads):
            if t.isRunning():
                t.quit()
                t.wait(2000)
        super().closeEvent(event)

    def _populate(self, entries: list[LogEntry]) -> None:
        self.table.setRowCount(len(entries))
        for r, entry in enumerate(entries):
            vals = [
                entry.timestamp, entry.level, entry.step, entry.message,
                entry.volume, entry.deed, entry.system_id, entry.run_id,
            ]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                item.setToolTip(v)
                self.table.setItem(r, c, item)

        sources = sorted({e.source_file for e in entries if e.source_file})
        if entries:
            self.lbl_source.setText(
                f"{len(entries)} log entry(s) found. Log file(s): {', '.join(Path(s).name for s in sources[:3])}"
            )
            self.btn_open_loc.setEnabled(bool(sources))
        else:
            self.lbl_source.setText("No log entries found for this record.")
            self.btn_open_loc.setEnabled(False)

    def _selected_source_file(self) -> Path | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._entries) and self._entries[row].source_file:
            return Path(self._entries[row].source_file)
        for e in self._entries:
            if e.source_file:
                return Path(e.source_file)
        return None

    def _update_open_button(self) -> None:
        self.btn_open_loc.setEnabled(self._selected_source_file() is not None)

    def _open_log_location(self) -> None:
        src = self._selected_source_file()
        if not src or not src.exists():
            QMessageBox.information(self, APP_NAME, "Log file is not available on disk.")
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", f"/select,{src}"])
        else:
            subprocess.Popen(["xdg-open", str(src.parent)])

    def _export(self, fmt: str) -> None:
        if not self._entries:
            QMessageBox.information(self, APP_NAME, "No log entries to export for this selection.")
            return
        suggested = f"Deed_{self.record.deed_no or 'volume'}_Logs.{fmt}"
        ext_filter = "CSV Files (*.csv)" if fmt == "csv" else "JSON Lines (*.jsonl)"
        dest, _ = QFileDialog.getSaveFileName(self, f"Export Logs ({fmt.upper()})", suggested, ext_filter)
        if not dest:
            return
        try:
            res = export_logs(self._entries, Path(dest), fmt=fmt)
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, f"Export failed: {exc}")
            return
        QMessageBox.information(
            self,
            APP_NAME,
            f"Exported {res.count} log entry(s) to:\n{res.path}",
        )
