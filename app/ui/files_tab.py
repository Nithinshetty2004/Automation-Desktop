from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)

from ..core.controller import RunState
from ..core.excel_service import ExcelFileInfo, ExcelKind, ExcelService, ExcelValidationResult
from ..core.paths import APP_NAME
from ..core.safe_restart import RestartPhase, SafeRestartService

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

        self.btn_refresh = QPushButton("Refresh")
        self.btn_upload = QPushButton("Upload .xlsx...", objectName="primary")
        self.btn_refresh.clicked.connect(on_refresh)
        self.btn_upload.clicked.connect(lambda: on_upload(self.kind))
        head.addWidget(self.btn_refresh)
        head.addWidget(self.btn_upload)
        root.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(6)
        self.fields: dict[str, QLabel] = {}
        rows = [
            ("filename", "Filename"),
            ("size", "Size"),
            ("modified", "Last modified"),
            ("rows", "Row count"),
            ("status", "Status"),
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

    def set_info(self, info: ExcelFileInfo) -> None:
        self.fields["filename"].setText(info.filename)
        self.fields["size"].setText(info.size_display)
        self.fields["modified"].setText(info.modified_display)
        self.fields["rows"].setText(str(info.row_count) if info.row_count is not None else "Unavailable")
        self.fields["status"].setText(info.status_note or "-")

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


class FilesTab(QWidget):
    """Tab for inspecting, validating, backing up, and replacing worklist.xlsx and THANA_NO.xlsx."""

    def __init__(
        self,
        excel_service: ExcelService,
        safe_restart: SafeRestartService,
        on_after_apply=None,
    ):
        super().__init__()
        self.excel_service = excel_service
        self.safe_restart = safe_restart
        self.on_after_apply = on_after_apply

        self._tx_busy = False
        self._op_busy = False
        self._active_threads: list[tuple[QThread, QObject]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(14)

        self.progress_lbl = QLabel("", objectName="muted")
        self.progress_lbl.setWordWrap(True)

        self.cards: dict[ExcelKind, ExcelCard] = {
            ExcelKind.WORKLIST: ExcelCard(
                ExcelKind.WORKLIST,
                "Worklist (worklist.xlsx)",
                "Volume queue validated using worklist.py before replacing the active worklist.",
                on_upload=self.start_upload_dialog,
                on_refresh=self.refresh_async,
            ),
            ExcelKind.THANA: ExcelCard(
                ExcelKind.THANA,
                "Thana Data (THANA_NO.xlsx)",
                "SRO / Circle / Thana / Village lookup validated using thana.py before replacing.",
                on_upload=self.start_upload_dialog,
                on_refresh=self.refresh_async,
            ),
        }

        root.addWidget(self.cards[ExcelKind.WORKLIST])
        root.addWidget(self.cards[ExcelKind.THANA])
        root.addWidget(self.progress_lbl)
        root.addStretch(1)

        self.refresh_sync()

    def _update_controls(self) -> None:
        busy = self._tx_busy or self._op_busy
        for card in self.cards.values():
            card.set_busy(busy)

    def set_transaction_busy(self, busy: bool) -> None:
        self._tx_busy = busy
        self._update_controls()

    def refresh_sync(self) -> None:
        for kind in (ExcelKind.WORKLIST, ExcelKind.THANA):
            info = self.excel_service.inspect_current(kind)
            self.cards[kind].set_info(info)

    def refresh_async(self) -> None:
        if self._op_busy:
            return
        self._op_busy = True
        self._update_controls()
        self.progress_lbl.setText("Inspecting current Excel files...")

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

        # Reject non-.xlsx quickly before spawning thread
        if source_path.suffix.lower() != ".xlsx":
            msg = f"Unsupported file type '{source_path.suffix or '(none)'}'. Only .xlsx files are supported."
            self.cards[kind].set_feedback(msg, is_error=True)
            QMessageBox.warning(self, APP_NAME, msg)
            return

        self._op_busy = True
        self._update_controls()
        self.cards[kind].set_feedback("")
        self.progress_lbl.setText(f"Validating {source_path.name} against {kind.value} rules...")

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
            card.set_feedback(
                f"Replaced {result.target_filename} ({result.row_count} rows). Backup verified.",
                is_error=False,
            )
        else:
            card.set_feedback(
                f"Validated ({result.row_count} rows) and queued for Safe Restart.",
                is_error=False,
            )

        if self.on_after_apply:
            self.on_after_apply()
