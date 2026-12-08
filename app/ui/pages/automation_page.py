from __future__ import annotations

import time

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QScrollArea,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...core.controller import RunState
from ...core.env_service import EnvService
from ...core.paths import APP_NAME
from ...core.safe_restart import RestartPhase
from ...core.system_info import RunHistoryEntry, load_execution_history
from ..components import (
    ActionButton, DataTable, EmptyState, LoadingIndicator, SectionHeader, StatusBadge, confirm_action,
)
from ..theme.tokens import STATE_STYLE, TEXT_SECONDARY

_STATE_TONE = {
    "stopped": "neutral",
    "starting": "info",
    "running": "success",
    "waiting_manual": "warning",
    "stopping": "warning",
    "restarting": "info",
    "error": "error",
}


class _HistoryWorker(QObject):
    finished = Signal(object)

    def __init__(self, log_service, active_run_id: str):
        super().__init__()
        self.log_service = log_service
        self.active_run_id = active_run_id

    def run(self) -> None:
        rows = load_execution_history(self.log_service, active_run_id=self.active_run_id, limit=100)
        self.finished.emit(rows)


class AutomationPage(QWidget):
    """Dedicated worker execution control, processing mode summary, and execution history page."""

    def __init__(
        self,
        ctl,
        on_change,
        safe_restart=None,
        env_service: EnvService | None = None,
        log_service=None,
        on_open_env=None,
        on_toast=None,
    ):
        super().__init__()
        self.ctl = ctl
        self.on_change = on_change
        self.safe_restart = safe_restart
        self.env_service = env_service
        self.log_service = log_service
        self.on_open_env = on_open_env
        self.on_toast = on_toast
        self._busy_history = False
        self._threads: list[tuple[QThread, QObject]] = []
        self._last_hist_refresh = 0.0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(20, 16, 20, 20)
        root.setSpacing(14)

        # Execution Control Card
        ctrl_card = QFrame(objectName="card")
        cl = QVBoxLayout(ctrl_card)
        cl.setContentsMargins(18, 16, 18, 16)
        cl.setSpacing(12)

        ch = QHBoxLayout()
        ch.addWidget(SectionHeader("Execution Control", "Start, gracefully stop, restart, or force-stop the worker"), 1)
        self.status_badge = StatusBadge("Stopped", "neutral")
        ch.addWidget(self.status_badge)
        cl.addLayout(ch)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(8)
        self.fields: dict[str, QLabel] = {}
        for idx, (k_name, title) in enumerate([
            ("status", "Current status"),
            ("duration", "Execution duration"),
            ("volume", "Current volume"),
            ("deed", "Current deed"),
        ]):
            kl = QLabel(title, objectName="key")
            vl = QLabel("-", objectName="value")
            vl.setWordWrap(True)
            row = idx // 2
            col = (idx % 2) * 2
            grid.addWidget(kl, row, col, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(vl, row, col + 1, Qt.AlignmentFlag.AlignTop)
            self.fields[k_name] = vl
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        cl.addLayout(grid)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_start = ActionButton("Start", "primary", "automation", parent=self)
        self.btn_stop = ActionButton("Graceful Stop", "secondary", parent=self)
        self.btn_restart = ActionButton("Restart", "secondary", "updates", parent=self)
        self.btn_continue = ActionButton("Continue (I submitted)", "accent", "check", parent=self)
        self.btn_force = ActionButton("Force Stop", "danger", "alert", parent=self)
        btn_row.addWidget(self.btn_start)
        btn_row.addWidget(self.btn_stop)
        btn_row.addWidget(self.btn_restart)
        btn_row.addWidget(self.btn_continue)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_force)
        cl.addLayout(btn_row)
        root.addWidget(ctrl_card)

        # Processing Configuration Summary Card
        cfg_card = QFrame(objectName="card")
        cfl = QVBoxLayout(cfg_card)
        cfl.setContentsMargins(18, 16, 18, 16)
        cfl.setSpacing(10)
        cfg_head = SectionHeader("Processing Configuration", "Active non-secret run settings from data/.env")
        self.btn_edit_env = ActionButton("Edit in Environment", "small", "env", parent=self)
        if on_open_env:
            self.btn_edit_env.clicked.connect(on_open_env)
        cfg_head.add_action(self.btn_edit_env)
        cfl.addWidget(cfg_head)

        cfg_grid = QGridLayout()
        cfg_grid.setHorizontalSpacing(24)
        cfg_grid.setVerticalSpacing(6)
        self.cfg_fields: dict[str, QLabel] = {}
        cfg_keys = [
            ("mode", "Processing mode"),
            ("deed_no", "Configured DEED_NO"),
            ("continue_after", "Continue after deed"),
            ("only_volumes", "ONLY_VOLUMES"),
            ("list_order", "LIST_ORDER"),
            ("max_deeds", "MAX_DEEDS"),
            ("auto_submit", "AUTO_SUBMIT"),
            ("on_failure", "ON_VOLUME_FAILURE"),
        ]
        for idx, (k_name, title) in enumerate(cfg_keys):
            kl = QLabel(title, objectName="key")
            vl = QLabel("-", objectName="value")
            vl.setWordWrap(True)
            row = idx // 2
            col = (idx % 2) * 2
            cfg_grid.addWidget(kl, row, col)
            cfg_grid.addWidget(vl, row, col + 1)
            self.cfg_fields[k_name] = vl
        cfg_grid.setColumnStretch(1, 1)
        cfg_grid.setColumnStretch(3, 1)
        cfl.addLayout(cfg_grid)
        root.addWidget(cfg_card)

        # Execution History Card
        hist_card = QFrame(objectName="card")
        hl = QVBoxLayout(hist_card)
        hl.setContentsMargins(18, 16, 18, 16)
        hl.setSpacing(10)
        hist_head = SectionHeader("Execution History", "Per-run deed outcomes recorded in centralized logs")
        self.btn_refresh_hist = ActionButton("Refresh", "small", "updates", parent=self)
        self.btn_refresh_hist.clicked.connect(self.refresh_history_async)
        hist_head.add_action(self.btn_refresh_hist)
        hl.addWidget(hist_head)

        self.hist_loading = LoadingIndicator("Loading execution history...")
        hl.addWidget(self.hist_loading)

        self.hist_table = DataTable([
            "RUN_ID", "Start Time", "End Time", "Processing Mode",
            "Total Deeds", "Successful", "Failed / Review", "Final Status",
        ])
        self.hist_table.setMinimumHeight(220)
        for c, w in ((0, 115), (1, 145), (2, 145), (4, 85), (5, 85), (6, 120), (7, 125)):
            self.hist_table.setColumnWidth(c, w)
        self.hist_table.horizontalHeader().setSectionResizeMode(3, self.hist_table.horizontalHeader().ResizeMode.Stretch)
        hl.addWidget(self.hist_table, 1)

        self.hist_empty = EmptyState("No execution runs recorded yet", "Start the automation to record run metrics here.", "clock")
        self.hist_empty.hide()
        hl.addWidget(self.hist_empty)
        root.addWidget(hist_card, 1)

        scroll.setWidget(content)
        outer.addWidget(scroll)

        self.btn_start.clicked.connect(self._start)
        self.btn_stop.clicked.connect(self._stop)
        self.btn_restart.clicked.connect(self._restart)
        self.btn_continue.clicked.connect(self._continue)
        self.btn_force.clicked.connect(self._force)

    def _guard(self, fn):
        try:
            fn()
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
        self.on_change()

    def _start(self):
        if not self.ctl.paths.system_id:
            if not confirm_action(self, APP_NAME, "SYSTEM_ID is not set in .env. Start anyway?"):
                return
        self._guard(self.ctl.start)

    def _stop(self):
        snap = self.ctl.snapshot()
        if not snap.stop_requested and self.safe_restart is not None:
            self.safe_restart.note_user_stop()
        self._guard(self.ctl.cancel_stop if snap.stop_requested else self.ctl.stop)

    def _restart(self):
        snap = self.ctl.snapshot()
        if snap.state == RunState.STOPPED:
            self._start()
            return
        if self.safe_restart is not None:
            self.safe_restart.request_restart(["manual worker restart"])
            if self.on_toast:
                self.on_toast("Restart Pending", "Worker will stop cleanly after current deed and restart.", "info")
            self.on_change()

    def _continue(self):
        self._guard(self.ctl.confirm_manual)

    def _force(self):
        if confirm_action(
            self,
            f"{APP_NAME} - Force Stop Confirmation",
            "Force stopping terminates the worker immediately.",
            "Any deed in progress may remain incomplete and will be retried on the next start.\n\nForce stop now?",
            confirm_danger=True,
        ):
            if self.safe_restart is not None:
                self.safe_restart.note_user_stop()
            self._guard(self.ctl.force_stop)

    def refresh(self, snap, restart_status=None):
        running = snap.state != RunState.STOPPED
        label, _ = STATE_STYLE.get(snap.state.value, ("Stopped", TEXT_SECONDARY))
        self.status_badge.set_status(label, _STATE_TONE.get(snap.state.value, "neutral"))
        self.fields["status"].setText(label)
        if running and snap.started_at:
            secs = max(0, int(time.time() - snap.started_at))
            m, s = divmod(secs, 60)
            self.fields["duration"].setText(f"{m:02d}:{s:02d}")
        else:
            self.fields["duration"].setText("-")
        self.fields["volume"].setText(snap.volume or "-")
        self.fields["deed"].setText(snap.deed or "-")

        restart_blocking = restart_status is not None and restart_status.phase in (
            RestartPhase.WAITING_MANUAL, RestartPhase.STOPPING, RestartPhase.TIMED_OUT, RestartPhase.APPLYING,
        )
        self.btn_start.setEnabled((not running) and (not restart_blocking))
        self.btn_stop.setEnabled(running and snap.state != RunState.WAITING_MANUAL)
        self.btn_stop.setText("Cancel Stop" if snap.stop_requested else "Graceful Stop")
        self.btn_restart.setEnabled(running and (not restart_blocking))
        self.btn_continue.setVisible(snap.state == RunState.WAITING_MANUAL)
        self.btn_force.setEnabled(running)

        vals = self.env_service.load().values if self.env_service else {}
        deed_no = (vals.get("DEED_NO") or "").strip()
        self.cfg_fields["mode"].setText(f"Specific Deed: {deed_no}" if deed_no else "Normal Worklist")
        self.cfg_fields["deed_no"].setText(deed_no or "(unset)")
        self.cfg_fields["continue_after"].setText(vals.get("CONTINUE_AFTER_DEED") or "false")
        self.cfg_fields["only_volumes"].setText(vals.get("ONLY_VOLUMES") or "(all)")
        self.cfg_fields["list_order"].setText(vals.get("LIST_ORDER") or "P,I")
        self.cfg_fields["max_deeds"].setText(vals.get("MAX_DEEDS") or "default")
        self.cfg_fields["auto_submit"].setText(vals.get("AUTO_SUBMIT") or "false")
        self.cfg_fields["on_failure"].setText(vals.get("ON_VOLUME_FAILURE") or "stop")

        if self.isVisible() and (time.monotonic() - self._last_hist_refresh) >= 6.0:
            self._last_hist_refresh = time.monotonic()
            self.refresh_history_async()

    def refresh_history_async(self) -> None:
        if self._busy_history or self.log_service is None:
            return
        self._busy_history = True
        self.btn_refresh_hist.setEnabled(False)
        self.hist_loading.start("Loading execution history...")

        active_run_id = getattr(self.ctl, "_info", {}).get("run_id", "") if hasattr(self.ctl, "_info") else ""
        thread = QThread(self)
        worker = _HistoryWorker(self.log_service, active_run_id)
        worker.moveToThread(thread)
        self._threads.append((thread, worker))
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_history_loaded, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._cleanup_threads, Qt.ConnectionType.QueuedConnection)
        thread.start()

    @Slot(object)
    def _on_history_loaded(self, rows: list[RunHistoryEntry]) -> None:
        self._busy_history = False
        self.btn_refresh_hist.setEnabled(True)
        self.hist_loading.stop()
        for t, _w in self._threads:
            if t.isRunning():
                t.quit()

        if not rows:
            self.hist_table.setRowCount(0)
            self.hist_table.hide()
            self.hist_empty.show()
            return

        self.hist_empty.hide()
        self.hist_table.show()
        self.hist_table.setSortingEnabled(False)
        self.hist_table.setRowCount(len(rows))
        for idx, r in enumerate(rows):
            vals = [
                r.run_id[:12] + ("..." if len(r.run_id) > 12 else ""),
                r.start_time,
                r.end_time,
                r.processing_mode,
                str(r.total_deeds),
                str(r.successful_deeds),
                str(r.failed_deeds),
                r.final_status,
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c == 0:
                    item.setToolTip(r.run_id)
                self.hist_table.setItem(idx, c, item)
        self.hist_table.setSortingEnabled(True)

    @Slot()
    def _cleanup_threads(self) -> None:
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
