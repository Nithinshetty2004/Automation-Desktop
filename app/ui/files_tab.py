from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QMessageBox, QScrollArea, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..core.controller import RunState
from ..core.excel_service import ExcelFileInfo, ExcelKind, ExcelService, ExcelValidationResult
from ..core.paths import APP_NAME
from ..core.safe_restart import RestartPhase, SafeRestartService
from .components import ActionButton, DataTable, EmptyState, LoadingIndicator, SectionHeader, StatusBadge

SB = QMessageBox.StandardButton


class _ValidateWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: ExcelService, kind: ExcelKind, path: Path):
        super().__init__()
        self.service = service
        self.kind = kind
        self.path = path

    def run(self) -> None:
        try:
            result = self.service.validate_file(self.kind, self.path)
        except Exception as exc:
            result = ExcelValidationResult(
                kind=self.kind,
                source_path=self.path,
                target_filename="",
                valid=False,
                error=str(exc),
            )
        self.finished.emit(result)


class _InspectWorker(QObject):
    finished = Signal(object)

    def __init__(self, service: ExcelService):
        super().__init__()
        self.service = service

    def run(self) -> None:
        infos = {
            ExcelKind.WORKLIST: self.service.inspect_current(ExcelKind.WORKLIST),
            ExcelKind.THANA: self.service.inspect_current(ExcelKind.THANA),
        }
        self.finished.emit(infos)


class ExcelCard(QFrame):
    """Card displaying current Excel metadata, validation status, and upload action."""

    def __init__(self, kind: ExcelKind, title: str, description: str, on_upload, on_refresh):
        super().__init__(objectName="card")
        self.kind = kind

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        head = QHBoxLayout()
        head_text = QVBoxLayout()
        head_text.setSpacing(2)
        head_text.addWidget(QLabel(title, objectName="section_title"))
        desc = QLabel(description, objectName="muted")
        desc.setWordWrap(True)
        head_text.addWidget(desc)
        head.addLayout(head_text, 1)

        self.status_pill = StatusBadge("Missing", "neutral")
        head.addWidget(self.status_pill)
        root.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(6)
        self.fields: dict[str, QLabel] = {}
        rows = [
            ("filename", "Filename"),
            ("size", "Size"),
            ("modified", "Last modified"),
            ("rows", "Record count"),
            ("status", "Validation status"),
        ]
        for idx, (key, label_text) in enumerate(rows):
            k = QLabel(label_text, objectName="key")
            v = QLabel("-", objectName="value")
            v.setWordWrap(True)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(k, idx, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, idx, 1)
            self.fields[key] = v
        grid.setColumnStretch(1, 1)
        root.addLayout(grid)

        self.error_lbl = QLabel("", objectName="error")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.hide()
        root.addWidget(self.error_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_refresh = ActionButton("Refresh", "secondary", "updates", parent=self)
        self.btn_upload = ActionButton("Upload .xlsx...", "primary", parent=self)
        self.btn_refresh.clicked.connect(on_refresh)
        self.btn_upload.clicked.connect(lambda: on_upload(self.kind))
        btn_row.addWidget(self.btn_refresh)
        btn_row.addWidget(self.btn_upload)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

    def set_info(self, info: ExcelFileInfo) -> None:
        self.fields["filename"].setText(info.filename)
        self.fields["size"].setText(info.size_display)
        self.fields["modified"].setText(info.modified_display)
        self.fields["rows"].setText(str(info.row_count) if info.row_count is not None else "Unavailable")
        self.fields["status"].setText(info.status_note or "-")
        if not info.exists:
            self.status_pill.set_status("Missing", "neutral")
        elif info.row_count is not None:
            self.status_pill.set_status("Valid", "success")
        else:
            self.status_pill.set_status("Warning", "warning")

    def set_feedback(self, message: str, is_error: bool = False) -> None:
        if not message:
            self.error_lbl.hide()
            self.error_lbl.setText("")
            return
        self.error_lbl.setObjectName("error" if is_error else "ok")
        self.error_lbl.style().unpolish(self.error_lbl)
        self.error_lbl.style().polish(self.error_lbl)
        self.error_lbl.setText(message)
        self.error_lbl.show()

    def set_busy(self, busy: bool) -> None:
        self.btn_upload.setEnabled(not busy)
        self.btn_refresh.setEnabled(not busy)


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


class FilesTab(QWidget):
    """Page for Worklist/Thana Excel management, validation, Safe Restart replacement, and backup restore."""

    def __init__(
        self,
        excel_service: ExcelService,
        safe_restart: SafeRestartService,
        on_after_apply=None,
        on_toast=None,
    ):
        super().__init__()
        self.excel_service = excel_service
        self.safe_restart = safe_restart
        self.on_after_apply = on_after_apply
        self.on_toast = on_toast

        self._tx_busy = False
        self._op_busy = False
        self._active_threads: list[tuple[QThread, QObject]] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(20, 16, 20, 20)
        root.setSpacing(14)

        self.loading_bar = LoadingIndicator("Validating Excel workbook...")
        root.addWidget(self.loading_bar)

        self.progress_lbl = QLabel("", objectName="muted")
        self.progress_lbl.setWordWrap(True)
        self.progress_lbl.hide()
        root.addWidget(self.progress_lbl)

        self.cards: dict[ExcelKind, ExcelCard] = {
            ExcelKind.WORKLIST: ExcelCard(
                ExcelKind.WORKLIST,
                "Worklist (worklist.xlsx)",
                "Normalized to worklist.xlsx and validated using worklist.py before replacing.",
                on_upload=self.start_upload_dialog,
                on_refresh=self.refresh_async,
            ),
            ExcelKind.THANA: ExcelCard(
                ExcelKind.THANA,
                "Thana Data (THANA_NO.xlsx)",
                "Normalized to THANA_NO.xlsx and validated using thana.py before replacing.",
                on_upload=self.start_upload_dialog,
                on_refresh=self.refresh_async,
            ),
        }

        cards_row = QHBoxLayout()
        cards_row.setSpacing(14)
        cards_row.addWidget(self.cards[ExcelKind.WORKLIST], 1)
        cards_row.addWidget(self.cards[ExcelKind.THANA], 1)
        root.addLayout(cards_row)

        # Backups Card
        bak_card = QFrame(objectName="card")
        bl = QVBoxLayout(bak_card)
        bl.setContentsMargins(18, 16, 18, 16)
        bl.setSpacing(10)

        bak_head = SectionHeader(
            "Workbook Backups",
            "Automatic verified backups created prior to replacements (select a backup to restore)",
        )
        self.btn_refresh_bak = ActionButton("Refresh", "small", "updates", parent=self)
        self.btn_restore_bak = ActionButton("Restore Backup...", "secondary", parent=self)
        self.btn_restore_bak.setEnabled(False)
        bak_head.add_action(self.btn_refresh_bak)
        bak_head.add_action(self.btn_restore_bak)
        bl.addWidget(bak_head)

        self.bak_table = DataTable(["Backup File", "Target Workbook", "Size", "Created Time"])
        self.bak_table.setMinimumHeight(180)
        self.bak_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for c, w in ((1, 140), (2, 100), (3, 165)):
            self.bak_table.setColumnWidth(c, w)
        bl.addWidget(self.bak_table, 1)

        self.bak_empty = EmptyState(
            "No workbook backups yet",
            "Backups of worklist.xlsx and THANA_NO.xlsx are created automatically before replacements.",
            "files",
        )
        self.bak_empty.hide()
        bl.addWidget(self.bak_empty)
        root.addWidget(bak_card, 1)

        scroll.setWidget(content)
        outer.addWidget(scroll)

        self.btn_refresh_bak.clicked.connect(self._refresh_backups)
        self.btn_restore_bak.clicked.connect(self._restore_selected_backup)
        self.bak_table.itemSelectionChanged.connect(
            lambda: self.btn_restore_bak.setEnabled((not (self._tx_busy or self._op_busy)) and self.bak_table.currentRow() >= 0)
        )

        self.refresh_sync()

    def _update_controls(self) -> None:
        busy = self._tx_busy or self._op_busy
        for card in self.cards.values():
            card.set_busy(busy)
        self.btn_restore_bak.setEnabled((not busy) and self.bak_table.currentRow() >= 0)

    def set_transaction_busy(self, busy: bool) -> None:
        self._tx_busy = busy
        self._update_controls()

    def refresh_sync(self) -> None:
        for kind in (ExcelKind.WORKLIST, ExcelKind.THANA):
            info = self.excel_service.inspect_current(kind)
            self.cards[kind].set_info(info)
        self._refresh_backups()

    def _refresh_backups(self) -> None:
        items = self.excel_service.list_excel_backups()
        if not items:
            self.bak_table.setRowCount(0)
            self.bak_table.hide()
            self.bak_empty.show()
            return
        self.bak_empty.hide()
        self.bak_table.show()
        self.bak_table.setSortingEnabled(False)
        self.bak_table.setRowCount(len(items))
        for r, entry in enumerate(items):
            vals = [
                entry["filename"],
                entry["target_name"],
                _fmt_size(entry["size_bytes"]),
                entry["created_display"],
            ]
            for c, val in enumerate(vals):
                it = QTableWidgetItem(val)
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole, entry)
                self.bak_table.setItem(r, c, it)
        self.bak_table.setSortingEnabled(True)

    def _restore_selected_backup(self) -> None:
        row = self.bak_table.currentRow()
        if row < 0:
            return
        item = self.bak_table.item(row, 0)
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, dict):
            return
        self.upload_file(entry["kind"], entry["path"])

    def refresh_async(self) -> None:
        if self._op_busy:
            return
        self._op_busy = True
        self._update_controls()
        self.loading_bar.start("Inspecting current Excel files...")

        thread = QThread(self)
        worker = _InspectWorker(self.excel_service)
        worker.moveToThread(thread)
        pair = (thread, worker)
        self._active_threads.append(pair)

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_inspected, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object)
    def _on_inspected(self, infos: dict) -> None:
        for kind, info in infos.items():
            self.cards[kind].set_info(info)
        self._refresh_backups()
        self.loading_bar.stop()
        self.progress_lbl.setText("")
        self._op_busy = False
        self._update_controls()
        for t, _w in self._active_threads:
            if isinstance(_w, _InspectWorker) and t.isRunning():
                t.quit()

    @Slot()
    def _cleanup_finished_threads(self) -> None:
        for pair in list(self._active_threads):
            t, w = pair
            if not t.isRunning():
                self._active_threads.remove(pair)
                w.deleteLater()
                t.deleteLater()

    def shutdown(self) -> None:
        for thread, _worker in list(self._active_threads):
            if thread.isRunning():
                thread.quit()
                thread.wait(2000)

    def start_upload_dialog(self, kind: ExcelKind) -> None:
        if self._op_busy or self._tx_busy:
            return
        selected, _ = QFileDialog.getOpenFileName(
            self,
            f"Select {kind.value.title()} Excel File (.xlsx)",
            str(self.excel_service.home),
            "Excel Workbooks (*.xlsx);;All Files (*)",
        )
        if not selected:
            return
        self.upload_file(kind, Path(selected))

    def upload_file(self, kind: ExcelKind, source_path: Path) -> None:
        """Validate `source_path` asynchronously, confirm, and submit to Safe Restart."""
        if self._op_busy or self._tx_busy:
            return
        kind = ExcelKind(kind)
        source_path = Path(source_path)

        if source_path.suffix.lower() != ".xlsx":
            msg = f"Unsupported file type '{source_path.suffix or '(none)'}'. Only .xlsx files are supported."
            self.cards[kind].set_feedback(msg, is_error=True)
            if self.on_toast:
                self.on_toast("Invalid Excel File", msg, "error")
            QMessageBox.warning(self, APP_NAME, msg)
            return

        self._op_busy = True
        self._update_controls()
        self.cards[kind].set_feedback("")
        self.loading_bar.start(f"Validating {source_path.name} against {kind.value} rules...")

        thread = QThread(self)
        worker = _ValidateWorker(self.excel_service, kind, source_path)
        worker.moveToThread(thread)
        pair = (thread, worker)
        self._active_threads.append(pair)

        thread.started.connect(worker.run)
        worker.finished.connect(self._on_validated, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_finished_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object)
    def _on_validated(self, result: ExcelValidationResult) -> None:
        self.loading_bar.stop()
        self.progress_lbl.setText("")
        self._op_busy = False
        self._update_controls()
        for t, w in self._active_threads:
            if isinstance(w, _ValidateWorker) and t.isRunning():
                t.quit()
        self._handle_validation_result(result)

    def _handle_validation_result(self, result: ExcelValidationResult) -> None:
        card = self.cards[result.kind]
        if not result.valid:
            card.set_feedback(f"Validation failed: {result.error}", is_error=True)
            if self.on_toast:
                self.on_toast("Excel Validation Failed", result.error, "error")
            QMessageBox.warning(
                self,
                APP_NAME,
                f"Validation failed for {result.source_path.name}:\n\n{result.error}",
            )
            return

        lines = [
            f"Source file: {result.source_path.name}",
            f"Target file: {result.target_filename}",
            result.summary,
        ]
        if result.warnings:
            lines.append("")
            lines.append("Warnings:")
            lines.extend(f"• {w}" for w in result.warnings[:5])

        worker_state = self.safe_restart.ctl.state
        restart_status = self.safe_restart.status()
        lines.append("")
        lines.append("A verified timestamped backup of the current file will be created before replacement.")
        if worker_state == RunState.WAITING_MANUAL or restart_status.phase == RestartPhase.WAITING_MANUAL:
            lines.append(
                "The worker is waiting for manual submission. Replacement will wait until you click Continue "
                "and the worker exits, then restart automatically."
            )
        elif worker_state != RunState.STOPPED or restart_status.phase in (
            RestartPhase.STOPPING, RestartPhase.TIMED_OUT
        ):
            lines.append(
                "The worker is running. Safe Restart will request a graceful stop, replace the file "
                "after exit, and restart the worker automatically."
            )
        else:
            lines.append("The worker is stopped and will remain stopped after replacement.")

        if QMessageBox.question(
            self,
            f"{APP_NAME} - Confirm Excel Upload",
            "\n".join(lines),
            SB.Yes | SB.No,
            SB.No,
        ) != SB.Yes:
            card.set_feedback("Upload cancelled.", is_error=False)
            return

        try:
            apply_result = self.safe_restart.apply_excel_upload(result.kind, result.source_path)
        except Exception as exc:
            card.set_feedback(f"Upload failed: {exc}", is_error=True)
            QMessageBox.warning(self, APP_NAME, str(exc))
            return

        if apply_result.applied_immediately:
            self.refresh_sync()
            msg = f"Replaced {result.target_filename} ({result.row_count} rows). Backup verified."
            card.set_feedback(msg, is_error=False)
            if self.on_toast:
                self.on_toast("File Replaced", msg, "success")
        else:
            msg = f"Validated ({result.row_count} rows) and queued for Safe Restart."
            card.set_feedback(msg, is_error=False)
            if self.on_toast:
                self.on_toast("Queued for Safe Restart", msg, "info")

        if self.on_after_apply:
            self.on_after_apply()
