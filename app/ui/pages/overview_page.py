from __future__ import annotations

import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QScrollArea, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...core.controller import RunState
from ...core.deeds_service import DeedsService
from ...core.env_service import EnvService
from ...core.paths import APP_NAME
from ...core.safe_restart import RestartPhase
from ...core.system_info import (
    chrome_connection_summary, disk_space_summary, last_successful_execution_time,
    recent_activity_entries,
)
from ...core.update_service import UpdateState, UpdateStatus
from ...core.version_service import load_version_info
from ..components import (
    ActionButton, DataTable, EmptyState, SectionHeader, StatCard, StatusBadge, confirm_action,
)
from ..theme.tokens import ERROR, INFO, STATE_STYLE, SUCCESS, TEXT_SECONDARY, WARNING

SB = QMessageBox.StandardButton

_STATE_TONE = {
    "stopped": "neutral",
    "starting": "info",
    "running": "success",
    "waiting_manual": "warning",
    "stopping": "warning",
    "restarting": "info",
    "error": "error",
}


def _fmt_counts(counts: dict) -> str:
    return ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none yet"


def _fmt_duration(started_at: float) -> str:
    if not started_at:
        return "-"
    secs = max(0, int(time.time() - started_at))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class OverviewPage(QWidget):
    """Operational Overview dashboard displaying live status, controls, metrics, activity, and system info."""

    def __init__(
        self,
        ctl,
        on_change,
        safe_restart=None,
        deeds_service: DeedsService | None = None,
        log_service=None,
        env_service: EnvService | None = None,
        on_open_updates=None,
        on_open_logs=None,
        on_toast=None,
    ):
        super().__init__()
        self.ctl = ctl
        self.on_change = on_change
        self.safe_restart = safe_restart
        self.deeds_service = deeds_service
        self.log_service = log_service
        self.env_service = env_service
        self.on_open_updates = on_open_updates
        self.on_open_logs = on_open_logs
        self.on_toast = on_toast
        self._last_sysinfo_ts = 0.0
        self._last_activity_ts = 0.0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(10)

        # Update notification banner (hidden unless update available / ready)
        self.update_banner = QFrame(objectName="banner_info")
        ub_layout = QHBoxLayout(self.update_banner)
        ub_layout.setContentsMargins(14, 10, 14, 10)
        self.update_banner_lbl = QLabel("")
        self.update_banner_lbl.setWordWrap(True)
        self.btn_open_updates = ActionButton("Open Updates", "primary", parent=self)
        self.btn_open_updates.setObjectName("small")
        if on_open_updates:
            self.btn_open_updates.clicked.connect(on_open_updates)
        ub_layout.addWidget(self.update_banner_lbl, 1)
        ub_layout.addWidget(self.btn_open_updates)
        self.update_banner.hide()
        root.addWidget(self.update_banner)

        # A + B: System Status & Execution Controls Card
        status_card = QFrame(objectName="card")
        sc_layout = QVBoxLayout(status_card)
        sc_layout.setContentsMargins(18, 16, 18, 16)
        sc_layout.setSpacing(12)

        top_head = QHBoxLayout()
        top_title_col = QVBoxLayout()
        top_title_col.setSpacing(2)
        top_title_col.addWidget(QLabel("System Status & Controls", objectName="section_title"))
        top_title_col.addWidget(QLabel("Live worker lifecycle state, active target, and operator controls", objectName="muted"))
        top_head.addLayout(top_title_col, 1)
        self.status_badge = StatusBadge("Stopped", "neutral")
        top_head.addWidget(self.status_badge)
        sc_layout.addLayout(top_head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(8)
        self.fields: dict[str, QLabel] = {}
        self.execution_type_combo = QComboBox()
        self.execution_type_combo.addItem("Batch mode", "batch")
        self.execution_type_combo.addItem("Synchronized mode", "sync")
        self.execution_type_combo.setCurrentIndex(0)
        self.execution_type_combo.setMaximumWidth(220)
        self.execution_type_combo.setToolTip(
            "Batch mode runs the 3-stage batch flow (default). Synchronized mode runs the normal sequential flow."
        )

        # Keep Execution type directly below Execution duration in the left column
        left_spec = [
            ("status", "Automation status"),
            ("mode", "Processing mode"),
            ("volume", "Current volume"),
            ("since", "Execution duration"),
            ("execution_type", "Execution type"),
            ("version", "Installed version"),
        ]
        right_spec = [
            ("system", "SYSTEM_ID"),
            ("selected_deed", "Configured DEED_NO"),
            ("deed", "Current deed"),
            ("last", "Last execution activity"),
            ("deeds", "Deed counters"),
            ("volumes", "Volume counters"),
        ]

        for row, (key, title) in enumerate(left_spec):
            k = QLabel(title, objectName="key")
            grid.addWidget(k, row, 0, Qt.AlignmentFlag.AlignVCenter if key == "execution_type" else Qt.AlignmentFlag.AlignTop)
            if key == "execution_type":
                grid.addWidget(self.execution_type_combo, row, 1, Qt.AlignmentFlag.AlignVCenter)
            else:
                v = QLabel("-", objectName="value")
                v.setWordWrap(True)
                v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                grid.addWidget(v, row, 1, Qt.AlignmentFlag.AlignTop)
                self.fields[key] = v

        for row, (key, title) in enumerate(right_spec):
            k = QLabel(title, objectName="key")
            v = QLabel("-", objectName="value")
            v.setWordWrap(True)
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(k, row, 2, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, row, 3, Qt.AlignmentFlag.AlignTop)
            self.fields[key] = v

        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        sc_layout.addLayout(grid)

        self.notice = QLabel("", objectName="error")
        self.notice.setWordWrap(True)
        self.notice.hide()
        sc_layout.addWidget(self.notice)

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        self.btn_start = ActionButton("Start", "primary", "automation", parent=self)
        self.btn_stop = ActionButton("Stop after current deed", "secondary", parent=self)
        self.btn_restart = ActionButton("Restart", "secondary", "updates", "Gracefully restart the running worker", parent=self)
        self.btn_continue = ActionButton("Continue (I submitted)", "accent", "check", parent=self)
        self.btn_force = ActionButton("Force stop", "danger", "alert", "Immediately terminate worker (requires confirmation)", parent=self)

        ctrl_row.addWidget(self.btn_start)
        ctrl_row.addWidget(self.btn_stop)
        ctrl_row.addWidget(self.btn_restart)
        ctrl_row.addWidget(self.btn_continue)
        ctrl_row.addStretch(1)
        ctrl_row.addWidget(self.btn_force)
        sc_layout.addLayout(ctrl_row)
        root.addWidget(status_card)

        # C: Compact Metrics Row
        stats_row = QHBoxLayout()
        stats_row.setSpacing(10)
        self.stat_cards: dict[str, StatCard] = {
            "total": StatCard("Total Deeds", "0", "From processing report", "deeds", TEXT_SECONDARY),
            "success": StatCard("Successful", "0", "Submitted cleanly", "check", SUCCESS),
            "failed": StatCard("Failed / Review", "0", "Failed or needs review", "alert", ERROR),
            "pending": StatCard("Pending", "0", "Queued / waiting", "clock", WARNING),
            "processing": StatCard("Processing", "0", "Active in progress", "activity", INFO),
            "rate": StatCard("Success Rate", "-", "Submitted / completed", "shield", SUCCESS),
        }
        for card in self.stat_cards.values():
            stats_row.addWidget(card, 1)
        root.addLayout(stats_row)

        # D + E: Recent Activity & System Information Split Row
        lower_row = QHBoxLayout()
        lower_row.setSpacing(14)

        # D. Recent Activity Card
        act_card = QFrame(objectName="card")
        act_l = QVBoxLayout(act_card)
        act_l.setContentsMargins(16, 14, 16, 14)
        act_l.setSpacing(10)
        act_head = SectionHeader("Recent Activity", "Latest centralized execution and system events")
        self.btn_view_all_logs = ActionButton("View all logs ->", "link", parent=self)
        if on_open_logs:
            self.btn_view_all_logs.clicked.connect(on_open_logs)
        act_head.add_action(self.btn_view_all_logs)
        act_l.addWidget(act_head)

        self.activity_table = DataTable(["Time", "Volume", "Deed", "Event", "Status"])
        self.activity_table.setMinimumHeight(185)
        self.activity_table.setColumnWidth(0, 82)
        self.activity_table.setColumnWidth(1, 130)
        self.activity_table.setColumnWidth(2, 65)
        self.activity_table.setColumnWidth(4, 82)
        self.activity_table.horizontalHeader().setStretchLastSection(False)
        self.activity_table.horizontalHeader().setSectionResizeMode(3, self.activity_table.horizontalHeader().ResizeMode.Stretch)
        act_l.addWidget(self.activity_table, 1)

        self.activity_empty = EmptyState("No recent activity", "Events appear once automation runs or configuration changes.", "activity")
        self.activity_empty.hide()
        act_l.addWidget(self.activity_empty)
        lower_row.addWidget(act_card, 3)

        # E. System Information Card
        sys_card = QFrame(objectName="card")
        sys_l = QVBoxLayout(sys_card)
        sys_l.setContentsMargins(16, 14, 16, 14)
        sys_l.setSpacing(10)
        sys_l.addWidget(SectionHeader("System Information", "Runtime health and host environment"))

        sys_grid = QGridLayout()
        sys_grid.setHorizontalSpacing(16)
        sys_grid.setVerticalSpacing(8)
        self.sys_fields: dict[str, QLabel] = {}
        sys_rows = [
            ("app_version", "Application version"),
            ("worker_proc", "Worker process"),
            ("chrome", "Chrome connection"),
            ("last_success", "Last successful execution"),
            ("update_avail", "Update availability"),
            ("disk", "Available disk space"),
        ]
        for idx, (k_name, label_txt) in enumerate(sys_rows):
            kl = QLabel(label_txt, objectName="key")
            vl = QLabel("-", objectName="value")
            vl.setWordWrap(True)
            sys_grid.addWidget(kl, idx, 0, Qt.AlignmentFlag.AlignTop)
            sys_grid.addWidget(vl, idx, 1)
            self.sys_fields[k_name] = vl
        sys_grid.setColumnStretch(1, 1)
        sys_l.addLayout(sys_grid)
        sys_l.addStretch(1)
        lower_row.addWidget(sys_card, 2)

        root.addLayout(lower_row, 1)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        self.btn_start.clicked.connect(self._start)
        self.btn_stop.clicked.connect(self._stop)
        self.btn_restart.clicked.connect(self._restart_worker)
        self.btn_continue.clicked.connect(self._continue)
        self.btn_force.clicked.connect(self._force)

    def _guard(self, fn):
        try:
            fn()
        except Exception as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
        self.on_change()

    def selected_execution_type(self) -> str:
        return str(self.execution_type_combo.currentData() or "batch")

    def set_execution_type(self, mode: str) -> None:
        idx = self.execution_type_combo.findData(mode)
        if idx >= 0:
            self.execution_type_combo.setCurrentIndex(idx)

    def _start(self):
        if not self.ctl.paths.system_id:
            if not confirm_action(
                self,
                APP_NAME,
                "SYSTEM_ID is not set in .env. Start automation anyway?",
            ):
                return
        if self.selected_execution_type() == "sync":
            self._guard(self.ctl.start)
        else:
            self._guard(lambda: self.ctl.start_batch(target_deeds=None))

    def _stop(self):
        snap = self.ctl.snapshot()
        if not snap.stop_requested and self.safe_restart is not None:
            self.safe_restart.note_user_stop()
        self._guard(self.ctl.cancel_stop if snap.stop_requested else self.ctl.stop)

    def _restart_worker(self):
        snap = self.ctl.snapshot()
        if snap.state == RunState.STOPPED:
            self._start()
            return
        if self.safe_restart is not None:
            doc = self.env_service.load() if self.env_service else None
            if doc is not None:
                # Re-apply current env triggers safe graceful worker restart without modifying values
                self.safe_restart.request_restart(["manual worker restart"])
                if self.on_toast:
                    self.on_toast("Restart Requested", "Worker will stop cleanly after current deed and restart.", "info")
                self.on_change()
                return
        self._stop()

    def _continue(self):
        self._guard(self.ctl.confirm_manual)

    def _force(self):
        if confirm_action(
            self,
            f"{APP_NAME} - Force Stop Confirmation",
            "Force stop kills the worker process immediately.",
            "A deed in progress may be left incomplete and will be retried on the next start.\n\nUse 'Stop after current deed' unless the worker is unresponsive.\n\nForce stop now?",
            confirm_danger=True,
        ):
            if self.safe_restart is not None:
                self.safe_restart.note_user_stop()
            self._guard(self.ctl.force_stop)

    def refresh(self, snap, restart_status=None, update_status: UpdateStatus | None = None):
        raw_state = snap.state.value
        if restart_status is not None and restart_status.phase in (
            RestartPhase.STOPPING,
            RestartPhase.APPLYING,
            RestartPhase.MONITORING_STARTUP,
        ):
            raw_state = "restarting"
        elif snap.state == RunState.STOPPED and snap.exit_code not in (None, 0):
            raw_state = "error"

        label, color = STATE_STYLE.get(snap.state.value, ("Stopped", TEXT_SECONDARY))
        if raw_state == "restarting":
            label = "Restart pending"
        self.status_badge.set_status(label, _STATE_TONE.get(raw_state, "neutral"))
        status_lbl = self.fields["status"]
        status_lbl.setText(label)
        status_lbl.setStyleSheet(f"color: {color}; font-weight: 700;")

        ver_info = load_version_info(home=self.ctl.paths.home)
        self.fields["version"].setText(f"{ver_info.version} (build {ver_info.build_number})")
        self.fields["system"].setText(snap.system_id or "(not set in .env)")
        self.fields["mode"].setText(snap.processing_mode or "Normal Worklist")
        self.fields["selected_deed"].setText(snap.selected_deed or "-")
        running = snap.state != RunState.STOPPED
        self.fields["since"].setText(_fmt_duration(snap.started_at) if running else "-")
        self.fields["volume"].setText(snap.volume or "-")
        self.fields["deed"].setText(snap.deed or "-")
        last = f"{snap.last_message}  [{snap.last_time}]" if snap.last_message else "-"
        self.fields["last"].setText(last[:300])
        self.fields["deeds"].setText(_fmt_counts(snap.deed_counts))
        self.fields["volumes"].setText(_fmt_counts(snap.volume_counts))

        # Update Stat Cards from authoritative counts
        dc = snap.deed_counts or {}
        succ = int(dc.get("submitted", 0) or dc.get("success", 0))
        fail = (
            int(dc.get("failed", 0))
            + int(dc.get("needs_review", 0))
            + int(dc.get("extraction_failed", 0))
        )
        pend = int(dc.get("pending", 0))
        proc = int(dc.get("in_progress", 0) or dc.get("processing", 0))
        total = sum(int(v) for v in dc.values())
        completed = succ + fail
        rate_txt = f"{(succ / completed) * 100:.0f}%" if completed > 0 else "-"

        self.stat_cards["total"].set_value(str(total))
        self.stat_cards["success"].set_value(str(succ))
        self.stat_cards["failed"].set_value(str(fail))
        self.stat_cards["pending"].set_value(str(pend))
        self.stat_cards["processing"].set_value(str(proc))
        self.stat_cards["rate"].set_value(rate_txt)

        restart_blocking = (
            restart_status is not None
            and restart_status.phase in (
                RestartPhase.WAITING_MANUAL,
                RestartPhase.STOPPING,
                RestartPhase.TIMED_OUT,
                RestartPhase.APPLYING,
            )
        )
        is_batch = running and getattr(snap, "execution_kind", "sync") == "batch"
        is_batch_filling = is_batch and ("Filling Forms" in (getattr(snap, "batch_stage", "") or ""))
        self.execution_type_combo.setEnabled((not running) and (not restart_blocking))
        self.btn_start.setEnabled((not running) and (not restart_blocking))
        if is_batch:
            self.btn_stop.setEnabled(is_batch_filling and snap.state != RunState.WAITING_MANUAL)
        else:
            self.btn_stop.setEnabled(running and snap.state != RunState.WAITING_MANUAL)
        self.btn_stop.setText("Cancel stop" if snap.stop_requested else "Stop after current deed")
        self.btn_restart.setEnabled(running and (not restart_blocking))
        self.btn_continue.setVisible(snap.state == RunState.WAITING_MANUAL)
        self.btn_force.setEnabled(running)

        if snap.state == RunState.WAITING_MANUAL:
            note = "Manual submission required: verify the portal form, submit the deed, then click Continue."
            if snap.stop_requested or (restart_status and restart_status.phase == RestartPhase.WAITING_MANUAL):
                note += " A stop or restart will proceed immediately after you continue."
        elif not running and snap.exit_code not in (None, 0):
            note = f"The last worker run ended with exit code {snap.exit_code}. Open Terminal or Logs to inspect details."
        else:
            note = ""
        self.notice.setText(note)
        self.notice.setVisible(bool(note))

        if update_status is not None and update_status.state in (
            UpdateState.UPDATE_AVAILABLE,
            UpdateState.UPDATE_REQUIRED,
            UpdateState.READY_TO_INSTALL,
        ):
            prefix = "Mandatory Update" if update_status.state == UpdateState.UPDATE_REQUIRED else "Update Available"
            self.update_banner_lbl.setText(
                f"{prefix}: Automation {update_status.latest_version} is available "
                f"(installed: {update_status.installed_version})."
            )
            self.update_banner.show()
        else:
            self.update_banner.hide()

        # Throttle heavier disk/network-socket/JSONL probes cleanly (every ~5s)
        now = time.monotonic()
        if self.isVisible() and (now - self._last_sysinfo_ts) >= 5.0:
            self._last_sysinfo_ts = now
            self._refresh_system_info(snap, ver_info, update_status)
        if self.isVisible() and (now - self._last_activity_ts) >= 3.0:
            self._last_activity_ts = now
            self._refresh_recent_activity()

    def _refresh_system_info(self, snap, ver_info, update_status: UpdateStatus | None) -> None:
        self.sys_fields["app_version"].setText(f"{ver_info.version} (Build {ver_info.build_number})")
        proc_txt = f"Active (PID {snap.pid})" if snap.pid else "Stopped (no active process)"
        self.sys_fields["worker_proc"].setText(proc_txt)

        env_vals = self.env_service.load().values if self.env_service else {}
        chrome = chrome_connection_summary(env_vals)
        self.sys_fields["chrome"].setText(chrome.detail)

        if self.log_service:
            self.sys_fields["last_success"].setText(last_successful_execution_time(self.log_service))
        else:
            self.sys_fields["last_success"].setText("-")

        if update_status is None:
            self.sys_fields["update_avail"].setText("-")
        elif not update_status.config_configured:
            self.sys_fields["update_avail"].setText("Not configured")
        elif update_status.state in (UpdateState.UPDATE_AVAILABLE, UpdateState.UPDATE_REQUIRED, UpdateState.READY_TO_INSTALL):
            self.sys_fields["update_avail"].setText(f"Available: v{update_status.latest_version}")
        else:
            self.sys_fields["update_avail"].setText(update_status.state.value)

        disk = disk_space_summary(self.ctl.paths.home)
        self.sys_fields["disk"].setText(disk.display if disk else "Unavailable")

    def _refresh_recent_activity(self) -> None:
        if self.log_service is None:
            self.activity_table.hide()
            self.activity_empty.show()
            return
        rows = recent_activity_entries(self.log_service, limit=10)
        if not rows:
            self.activity_table.setRowCount(0)
            self.activity_table.hide()
            self.activity_empty.show()
            return
        self.activity_empty.hide()
        self.activity_table.show()
        self.activity_table.setSortingEnabled(False)
        self.activity_table.setRowCount(len(rows))
        for idx, entry in enumerate(rows):
            t_disp = entry.timestamp.split("T", 1)[1].split("+", 1)[0] if "T" in entry.timestamp else entry.timestamp
            vals = [
                t_disp or "-",
                entry.volume or "-",
                entry.deed or "-",
                entry.message[:140] or entry.step or "-",
                entry.level or "INFO",
            ]
            for c, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                item.setToolTip(entry.message or txt)
                self.activity_table.setItem(idx, c, item)
        self.activity_table.setSortingEnabled(True)
