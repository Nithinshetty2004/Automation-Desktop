import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QIcon, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
    QPlainTextEdit, QPushButton, QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)

from ..core.access import AccessSession, LocalBackend
from ..core.applog import AppLogger
from ..core.controller import Controller, RunState
from ..core.crops_cleanup import CropsCleanupService
from ..core.deeds_service import DeedsService
from ..core.downloads_service import DownloadsService
from ..core.env_service import EnvService
from ..core.excel_service import ExcelService
from ..core.log_retention import LogRetentionService
from ..core.paths import APP_NAME, app_root, asset, is_frozen
from ..core.data_location import DataLocationService
from ..core.preferences import PreferencesService, UserPreferences
from ..core.safe_restart import RestartPhase, SafeRestartService, SafeRestartStatus
from ..core.update_service import UpdateService, UpdateState, UpdateStatus
from ..core.version_service import load_version_info
from ..core.workspace_files_service import WorkspaceFilesService
from .components import NAV_ITEMS, NotificationCenterDialog, Sidebar, ToastManager, TopBar
from .theme import STATE_STYLE
from .theme.tokens import TEXT_SECONDARY
from .theme.theme_manager import ThemeManager
from .pages.automation_page import AutomationPage
from .pages.deeds_page import DeedsPage
from .pages.downloads_page import DownloadsPage
from .pages.environment_page import EnvironmentPage
from .pages.explorer_page import ExplorerPage
from .pages.files_page import FilesPage
from .pages.logs_page import LogsPage
from .pages.overview_page import OverviewPage
from .pages.security_page import SecurityPage
from .pages.settings_page import SettingsPage
from .pages.terminal_page import TerminalPage
from .pages.updates_page import UpdatesPage

SB = QMessageBox.StandardButton


def _fmt_counts(counts):
    return ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "none yet"


def _fmt_since(ts):
    if not ts:
        return "-"
    secs = int(time.time() - ts)
    h, rem = divmod(secs, 3600)
    return f"{time.strftime('%H:%M', time.localtime(ts))}  ({h}h {rem // 60}m)"


def _fmt_mmss(seconds):
    secs = max(0, int(seconds))
    m, s = divmod(secs, 60)
    return f"{m:02d}:{s:02d}"


class DashboardTab(QWidget):
    def __init__(self, ctl, on_change, safe_restart=None, on_open_updates=None):
        super().__init__()
        self.ctl, self.on_change = ctl, on_change
        self.safe_restart = safe_restart
        self.on_open_updates = on_open_updates
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(14)

        self.update_banner = QFrame(objectName="banner_info")
        ub_layout = QHBoxLayout(self.update_banner)
        ub_layout.setContentsMargins(12, 8, 12, 8)
        self.update_banner_lbl = QLabel("")
        self.update_banner_lbl.setWordWrap(True)
        self.btn_open_updates = QPushButton("Open Updates", objectName="small")
        if on_open_updates:
            self.btn_open_updates.clicked.connect(on_open_updates)
        ub_layout.addWidget(self.update_banner_lbl, 1)
        ub_layout.addWidget(self.btn_open_updates)
        self.update_banner.hide()
        root.addWidget(self.update_banner)

        card = QFrame(objectName="card")
        grid = QGridLayout(card)
        grid.setContentsMargins(18, 16, 18, 16)
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(8)
        self.fields = {}
        rows = [
            ("version", "Installed version"),
            ("system", "System ID"),
            ("mode", "Processing mode"),
            ("selected_deed", "Selected deed"),
            ("status", "Status"),
            ("since", "Running since"),
            ("volume", "Current volume"),
            ("deed", "Current deed"),
            ("last", "Last activity"),
            ("deeds", "Deeds"),
            ("volumes", "Volumes"),
        ]
        for i, (key, text) in enumerate(rows):
            k = QLabel(text, objectName="key")
            v = QLabel("-", objectName="value")
            v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v.setWordWrap(True)
            grid.addWidget(k, i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v, i, 1)
            self.fields[key] = v
        grid.setColumnStretch(1, 1)
        root.addWidget(card)

        self.notice = QLabel("", objectName="muted")
        self.notice.setWordWrap(True)
        root.addWidget(self.notice)

        row = QHBoxLayout()
        self.btn_start = QPushButton("Start", objectName="primary")
        self.btn_stop = QPushButton("Stop after current deed")
        self.btn_continue = QPushButton("Continue (I submitted)", objectName="accent")
        self.btn_force = QPushButton("Force stop", objectName="danger")
        for b in (self.btn_start, self.btn_stop, self.btn_continue, self.btn_force):
            row.addWidget(b)
        row.addStretch(1)
        root.addLayout(row)
        root.addStretch(1)

        self.btn_start.clicked.connect(self._start)
        self.btn_stop.clicked.connect(self._stop)
        self.btn_continue.clicked.connect(self._continue)
        self.btn_force.clicked.connect(self._force)

    def _guard(self, fn):
        try:
            fn()
        except Exception as exc:  # shown to the person, never silent
            QMessageBox.warning(self, APP_NAME, str(exc))
        self.on_change()

    def _start(self):
        if not self.ctl.paths.system_id:
            if QMessageBox.question(
                self, APP_NAME, "SYSTEM_ID is not set in .env. Start anyway?",
                SB.Yes | SB.No, SB.No,
            ) != SB.Yes:
                return
        self._guard(self.ctl.start)

    def _stop(self):
        snap = self.ctl.snapshot()
        if not snap.stop_requested and self.safe_restart is not None:
            self.safe_restart.note_user_stop()
        self._guard(self.ctl.cancel_stop if snap.stop_requested else self.ctl.stop)

    def _continue(self):
        self._guard(self.ctl.confirm_manual)

    def _force(self):
        if QMessageBox.question(
            self, APP_NAME,
            "Force stop kills the run immediately. A deed in progress may be left half-done and "
            "will be retried on the next start.\n\nUse 'Stop after current deed' unless the run is stuck.\n\nForce stop now?",
            SB.Yes | SB.No, SB.No,
        ) == SB.Yes:
            if self.safe_restart is not None:
                self.safe_restart.note_user_stop()
            self._guard(self.ctl.force_stop)

    def refresh(self, snap, restart_status=None, update_status: UpdateStatus | None = None):
        label, color = STATE_STYLE[snap.state.value]
        status = self.fields["status"]
        status.setText(label)
        status.setStyleSheet(f"color: {color}; font-weight: 700;")
        ver_info = load_version_info(home=self.ctl.paths.home)
        self.fields["version"].setText(f"{ver_info.version} (build {ver_info.build_number})")
        self.fields["system"].setText(snap.system_id or "(not set in .env)")
        self.fields["mode"].setText(snap.processing_mode or "Normal Worklist")
        self.fields["selected_deed"].setText(snap.selected_deed or "-")
        running = snap.state != RunState.STOPPED
        self.fields["since"].setText(_fmt_since(snap.started_at) if running else "-")
        self.fields["volume"].setText(snap.volume or "-")
        self.fields["deed"].setText(snap.deed or "-")
        last = f"{snap.last_message}  [{snap.last_time}]" if snap.last_message else "-"
        self.fields["last"].setText(last[:300])
        self.fields["deeds"].setText(_fmt_counts(snap.deed_counts))
        self.fields["volumes"].setText(_fmt_counts(snap.volume_counts))

        restart_blocking = (
            restart_status is not None
            and restart_status.phase in (
                RestartPhase.WAITING_MANUAL,
                RestartPhase.STOPPING,
                RestartPhase.TIMED_OUT,
                RestartPhase.APPLYING,
            )
        )
        self.btn_start.setEnabled((not running) and (not restart_blocking))
        self.btn_stop.setEnabled(running and snap.state != RunState.WAITING_MANUAL)
        self.btn_stop.setText("Cancel stop" if snap.stop_requested else "Stop after current deed")
        self.btn_continue.setVisible(snap.state == RunState.WAITING_MANUAL)
        self.btn_force.setEnabled(running)

        if snap.state == RunState.WAITING_MANUAL:
            note = "Check the portal page and submit the deed yourself, then click Continue."
            if snap.stop_requested or (restart_status and restart_status.phase == RestartPhase.WAITING_MANUAL):
                note += " A stop/restart is pending and will proceed right after you continue."
        elif not running and snap.exit_code not in (None, 0):
            note = f"The last run ended with an error (exit code {snap.exit_code}). See the Terminal tab."
        else:
            note = ""
        self.notice.setText(note)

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


class TerminalTab(QWidget):
    def __init__(self, ctl, log_service=None):
        super().__init__()
        self.ctl = ctl
        self.log_viewer = None
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)

        live_widget = QWidget()
        live_layout = QVBoxLayout(live_widget)
        live_layout.setContentsMargins(0, 8 if log_service else 0, 0, 0)
        bar = QHBoxLayout()
        self.follow = QCheckBox("Follow output")
        self.follow.setChecked(True)
        clear = QPushButton("Clear view")
        clear.clicked.connect(lambda: self.view.clear())
        bar.addWidget(self.follow)
        bar.addStretch(1)
        bar.addWidget(clear)
        live_layout.addLayout(bar)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(5000)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        live_layout.addWidget(self.view, 1)

        if log_service is not None:
            self.subtabs = QTabWidget()
            self.subtabs.addTab(live_widget, "Live Output")
            self.log_viewer = LogViewerWidget(log_service)
            self.subtabs.addTab(self.log_viewer, "Centralized Logs && Export")
            root.addWidget(self.subtabs, 1)
        else:
            root.addWidget(live_widget, 1)

    def append(self, text):
        if not text:
            return
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        bar = self.view.verticalScrollBar()
        keep = bar.value()
        self.view.moveCursor(QTextCursor.MoveOperation.End)
        self.view.insertPlainText(text)
        bar.setValue(bar.maximum() if self.follow.isChecked() else keep)

    def shutdown(self):
        if self.log_viewer is not None:
            self.log_viewer.shutdown()


class RestartBanner(QFrame):
    """Persistent Safe Restart & Startup Recovery status banner across all tabs."""

    def __init__(self, on_cancel, on_continue_wait, on_force_stop, on_rollback, on_dismiss):
        super().__init__(objectName="banner_pending")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(10)

        self.message_lbl = QLabel("", objectName="value")
        self.message_lbl.setWordWrap(True)
        layout.addWidget(self.message_lbl, 1)

        self.btn_continue_wait = QPushButton("Continue Waiting", objectName="small")
        self.btn_force_stop = QPushButton("Force Stop...", objectName="danger")
        self.btn_cancel = QPushButton("Cancel Restart", objectName="small")
        self.btn_rollback = QPushButton("Restore Backup...", objectName="accent")
        self.btn_dismiss = QPushButton("Dismiss", objectName="small")

        for btn in (
            self.btn_continue_wait,
            self.btn_force_stop,
            self.btn_cancel,
            self.btn_rollback,
            self.btn_dismiss,
        ):
            layout.addWidget(btn)

        self.btn_cancel.clicked.connect(on_cancel)
        self.btn_continue_wait.clicked.connect(on_continue_wait)
        self.btn_force_stop.clicked.connect(on_force_stop)
        self.btn_rollback.clicked.connect(on_rollback)
        self.btn_dismiss.clicked.connect(on_dismiss)
        self.hide()

    def _set_style(self, obj_name: str) -> None:
        if self.objectName() != obj_name:
            self.setObjectName(obj_name)
            self.style().unpolish(self)
            self.style().polish(self)

    def update_status(self, st: SafeRestartStatus) -> None:
        for b in (
            self.btn_continue_wait,
            self.btn_force_stop,
            self.btn_cancel,
            self.btn_rollback,
            self.btn_dismiss,
        ):
            b.hide()

        if st.phase == RestartPhase.IDLE:
            if st.last_error:
                self._set_style("banner_danger")
                self.message_lbl.setText(f"Safe Restart error: {st.last_error}")
                self.show()
            else:
                self.hide()
            return

        pending = ", ".join(st.pending_labels) or "pending changes"
        if st.phase == RestartPhase.WAITING_MANUAL:
            self._set_style("banner_pending")
            self.message_lbl.setText(
                f"Restart Pending ({pending}): waiting for manual deed submission. "
                "Click Continue on Dashboard when ready; Safe Restart will proceed after you continue."
            )
            self.btn_cancel.show()
            self.show()
        elif st.phase == RestartPhase.STOPPING:
            self._set_style("banner_pending")
            elapsed = _fmt_mmss(st.elapsed_s)
            limit = _fmt_mmss(st.timeout_s)
            self.message_lbl.setText(
                f"Restart Pending ({pending}): waiting for worker to finish current deed and exit "
                f"(Elapsed: {elapsed} / {limit})."
            )
            self.btn_cancel.show()
            self.show()
        elif st.phase == RestartPhase.TIMED_OUT:
            self._set_style("banner_danger")
            elapsed = _fmt_mmss(st.elapsed_s)
            self.message_lbl.setText(
                f"Restart Pending ({pending}): graceful stop timed out after {elapsed}. "
                "Choose Continue Waiting or Force Stop."
            )
            self.btn_continue_wait.show()
            self.btn_force_stop.show()
            self.btn_cancel.show()
            self.show()
        elif st.phase == RestartPhase.APPLYING:
            self._set_style("banner_info")
            self.message_lbl.setText("Applying validated changes and restarting worker...")
            self.show()
        elif st.phase == RestartPhase.MONITORING_STARTUP:
            self._set_style("banner_info")
            self.message_lbl.setText("Worker restarted. Monitoring startup stability...")
            self.show()
        elif st.phase == RestartPhase.STARTUP_FAILED:
            self._set_style("banner_danger")
            backups = ", ".join(
                f"{Path_name(a)}" for a in st.rollback_items if a.backup_path is not None
            ) or "none"
            self.message_lbl.setText(
                f"Startup failed: {st.failure_reason} Backup available: {backups}."
            )
            if any(a.backup_path is not None for a in st.rollback_items):
                self.btn_rollback.show()
            self.btn_dismiss.show()
            self.show()


def Path_name(artifact) -> str:
    return f"{artifact.backup_path.name} -> {artifact.label}"


class MainWindow(QMainWindow):
    def __init__(
        self,
        ctl=None,
        access_session=None,
        safe_restart=None,
        retention_service=None,
        crops_cleanup=None,
        update_service=None,
        workspace_root=None,
    ):
        super().__init__()
        self.ctl = ctl or Controller()
        self.logger = AppLogger(
            self.ctl.paths.app_log_file,
            logs_dir=self.ctl.paths.logs_dir,
            env_path=self.ctl.paths.env_file,
        )
        self.log_service = self.logger.service
        self.log_service.migrate_legacy_run_logs(self.ctl.paths.returned_dir)

        self.access_session = access_session or AccessSession(LocalBackend(), timeout_s=300)
        default_workspace_root = self.ctl.paths.home if is_frozen() else app_root()
        self.workspace_files_service = WorkspaceFilesService(
            root=workspace_root or default_workspace_root,
            access_session=self.access_session,
            logger=self.logger,
        )
        self.env_service = EnvService(
            env_path=self.ctl.paths.env_file,
            example_path=self.ctl.paths.env_example_file,
            backups_dir=self.ctl.paths.backups_dir,
            access_session=self.access_session,
            logger=self.logger,
        )
        self.excel_service = ExcelService(
            home=self.ctl.paths.home,
            backups_dir=self.ctl.paths.backups_dir,
            logger=self.logger,
        )
        self.deeds_service = DeedsService(
            report_file=self.ctl.paths.report_file,
            returned_dir=self.ctl.paths.returned_dir,
            log_service=self.log_service,
        )
        self.downloads_service = DownloadsService(
            downloads_dir=self.ctl.paths.out_dir,
            logger=self.logger,
            export_history_path=self.ctl.paths.control_dir / "downloads_zip_history.json",
        )
        self.retention_service = retention_service or LogRetentionService(
            logs_dir=self.ctl.paths.logs_dir,
            control_dir=self.ctl.paths.control_dir,
            logger=self.logger,
        )
        self.retention_service.cleanup_once()
        self.retention_service.start_periodic(86400.0)

        self.crops_cleanup = crops_cleanup or CropsCleanupService(
            crops_dir=self.ctl.paths.crops_dir,
            logger=self.logger,
        )
        self.safe_restart = safe_restart or SafeRestartService(
            controller=self.ctl,
            env_service=self.env_service,
            excel_service=self.excel_service,
            logger=self.logger,
        )
        self.update_service = update_service or UpdateService(
            paths=self.ctl.paths,
            controller=self.ctl,
            logger=self.logger,
        )
        self.preferences_service = PreferencesService(self.ctl.paths.home)
        self.preferences: UserPreferences = self.preferences_service.load()
        self.theme_manager = ThemeManager(self.preferences.accent_color, self.preferences.ui_theme)
        app = QApplication.instance()
        if app is not None:
            self.theme_manager.apply(app)
        self._updating_restarting = False

        self._last_applied_count = self.safe_restart.status().applied_count
        self._last_restart_phase = RestartPhase.IDLE
        self._prompted_startup_failed = False
        self._prompted_timeout = False

        self.setWindowTitle(APP_NAME)
        self.resize(1280, 760)
        icon = asset("icon.png")
        if icon.exists():
            self.setWindowIcon(QIcon(str(icon)))

        ver_info = load_version_info(home=self.ctl.paths.home)
        central = QWidget(objectName="app_shell")
        outer = QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.sidebar = Sidebar(
            APP_NAME,
            ver_info.version,
            str(icon) if icon.exists() else "",
            collapsed=self.preferences.sidebar_collapsed,
        )
        outer.addWidget(self.sidebar)

        content = QWidget(objectName="page_container")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.topbar = TopBar()
        content_layout.addWidget(self.topbar)
        self.restart_banner = RestartBanner(
            on_cancel=self._on_cancel_restart,
            on_continue_wait=self._on_continue_waiting,
            on_force_stop=self._on_restart_force_stop,
            on_rollback=self._on_confirm_rollback,
            on_dismiss=self._on_dismiss_rollback,
        )
        content_layout.addWidget(self.restart_banner)
        self.page_stack = QStackedWidget()
        content_layout.addWidget(self.page_stack, 1)
        outer.addWidget(content, 1)
        self.setCentralWidget(central)

        self.toast_manager = ToastManager(self, on_history_changed=self._update_notification_count)
        self.toast_manager.enabled = self.preferences.notifications_enabled
        self.btn_about = self.topbar.btn_about
        self.sys_label = self.topbar.sys_chip
        self.topbar.about_clicked.connect(self._show_about_dialog)
        self.topbar.security_clicked.connect(lambda: self.navigate_page("security"))
        self.topbar.notifications_clicked.connect(self._show_notifications)
        self.sidebar.page_selected.connect(self.navigate_page)
        self.sidebar.collapsed_changed.connect(self._on_sidebar_collapsed)

        self.logs_page = LogsPage(self.log_service, on_toast=self.show_toast)
        self.terminal = TerminalPage(
            self.ctl,
            log_service=self.log_service,
            shared_log_viewer=self.logs_page,
            on_open_logs=lambda: self.navigate_page("logs"),
            follow_default=self.preferences.terminal_follow_output,
            font_size=self.preferences.terminal_font_size,
        )
        self.dashboard = OverviewPage(
            self.ctl,
            self.refresh,
            safe_restart=self.safe_restart,
            deeds_service=self.deeds_service,
            log_service=self.log_service,
            env_service=self.env_service,
            on_open_updates=lambda: self.navigate_page("updates"),
            on_open_logs=lambda: self.navigate_page("logs"),
            on_toast=self.show_toast,
        )
        self.automation_page = AutomationPage(
            self.ctl,
            self.refresh,
            safe_restart=self.safe_restart,
            env_service=self.env_service,
            log_service=self.log_service,
            on_open_env=lambda: self.navigate_page("env"),
            on_toast=self.show_toast,
        )
        self.deeds_tab = DeedsPage(self.deeds_service)
        self.downloads_tab = DownloadsPage(
            self.downloads_service, self.access_session, self.ctl, on_toast=self.show_toast
        )
        self.env_tab = EnvironmentPage(
            env_service=self.env_service,
            safe_restart=self.safe_restart,
            access_session=self.access_session,
            on_after_apply=self.refresh,
        )
        self.files_tab = FilesPage(
            excel_service=self.excel_service,
            safe_restart=self.safe_restart,
            on_after_apply=self.refresh,
            on_toast=self.show_toast,
        )
        self.explorer_page = ExplorerPage(
            self.workspace_files_service,
            self.access_session,
            on_toast=self.show_toast,
        )
        self.security_page = SecurityPage(
            self.access_session,
            get_system_id=lambda: self.ctl.paths.system_id,
            on_toast=self.show_toast,
        )
        self.updates_tab = UpdatesPage(
            update_service=self.update_service,
            on_request_app_close=self._close_for_update,
            on_status_changed=lambda _st: self.refresh(),
        )
        self.settings_page = SettingsPage(
            self.preferences_service,
            on_preferences_changed=self._apply_preferences,
            app_info=f"{APP_NAME} {ver_info.version} (Build {ver_info.build_number})",
            data_location_service=DataLocationService(),
            current_data_home=self.ctl.paths.home,
            can_change_data_location=lambda: self.ctl.state == RunState.STOPPED,
            data_location_enabled=is_frozen(),
        )
        self.pages: dict[str, QWidget] = {
            "overview": self.dashboard,
            "automation": self.automation_page,
            "deeds": self.deeds_tab,
            "downloads": self.downloads_tab,
            "terminal": self.terminal,
            "logs": self.logs_page,
            "files": self.files_tab,
            "explorer": self.explorer_page,
            "env": self.env_tab,
            "updates": self.updates_tab,
            "security": self.security_page,
            "settings": self.settings_page,
        }
        for item in NAV_ITEMS:
            self.page_stack.addWidget(self.pages[item.key])
        self.navigate_page(self.preferences.last_page, persist=False)

        self.deeds_tab.set_default_page_size(self.preferences.default_page_size)
        self.sidebar.set_accent(self.preferences.accent_color)

        self.terminal.append(self.ctl.recent_output())
        self._tick_n = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(500)
        self.refresh()

        if self.preferences.auto_check_updates_on_start and self.update_service.should_auto_check():
            QTimer.singleShot(1500, lambda: self.updates_tab.check_updates_async(force=False))

    def _show_about_dialog(self):
        info = load_version_info(home=self.ctl.paths.home)
        QMessageBox.information(
            self,
            f"About {APP_NAME}",
            f"{info.app_name}\n"
            f"Version: {info.version} (Build {info.build_number})\n"
            f"Data Schema: v{info.data_schema_version}\n"
            f"Install Directory: {info.install_dir}\n"
            f"Data Directory: {info.data_dir}\n"
            f"Updates Directory: {self.ctl.paths.updates_dir}",
        )

    def navigate_page(self, key: str, persist: bool = True) -> None:
        item = next((entry for entry in NAV_ITEMS if entry.key == key), None)
        if item is None:
            item = next(entry for entry in NAV_ITEMS if entry.key == "overview")
        self.page_stack.setCurrentWidget(self.pages[item.key])
        self.sidebar.set_active(item.key)
        self.topbar.set_page(item.label, item.description)

        if persist and self.preferences.last_page != item.key:
            updated = UserPreferences(
                **{**self.preferences.__dict__, "last_page": item.key}
            )
            try:
                self.preferences = self.preferences_service.save(updated)
            except OSError as exc:
                QMessageBox.warning(self, APP_NAME, f"Could not save the last page preference: {exc}")
            else:
                self.settings_page.set_last_page(item.key)

    def _on_sidebar_collapsed(self, collapsed: bool) -> None:
        if not hasattr(self, "settings_page"):
            return
        checkbox = self.settings_page.sidebar_collapsed
        checkbox.blockSignals(True)
        checkbox.setChecked(collapsed)
        checkbox.blockSignals(False)
        self.settings_page._update_dirty_state()

    def _apply_preferences(self, prefs: UserPreferences) -> None:
        self.preferences = prefs
        self.theme_manager.set_theme(prefs.accent_color, prefs.ui_theme, QApplication.instance())
        self.sidebar.set_accent(prefs.accent_color)
        self.sidebar.set_collapsed(prefs.sidebar_collapsed, emit=False)
        self.toast_manager.enabled = prefs.notifications_enabled
        self.deeds_tab.set_default_page_size(prefs.default_page_size)
        self.terminal.set_follow_default(prefs.terminal_follow_output)
        self.terminal.set_terminal_font_size(prefs.terminal_font_size)
        self.show_toast("Settings Saved", "Your desktop preferences have been saved.", "success")

    def show_toast(self, title: str, message: str = "", level: str = "info") -> None:
        self.toast_manager.show_toast(title, message, level)

    def _update_notification_count(self) -> None:
        if hasattr(self, "topbar") and hasattr(self, "toast_manager"):
            self.topbar.notif_btn.setText(str(self.toast_manager.unread_count))

    def _show_notifications(self) -> None:
        dialog = NotificationCenterDialog(
            self.toast_manager.history,
            self.toast_manager.mark_as_read,
            self,
        )
        dialog.exec()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "toast_manager"):
            self.toast_manager.reposition()

    def _close_for_update(self):
        self._updating_restarting = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _on_cancel_restart(self):
        self.safe_restart.cancel_restart()
        self.refresh()

    def _on_continue_waiting(self):
        self._prompted_timeout = False
        self.safe_restart.continue_waiting()
        self.refresh()

    def _on_restart_force_stop(self):
        answer = QMessageBox.question(
            self,
            f"{APP_NAME} - Force Stop Confirmation",
            "Force stopping kills the worker process immediately.\n\n"
            "WARNING: The current deed may be left in an inconsistent or partially filled state!\n\n"
            "Do you want to Force Stop now and apply the pending changes?",
            SB.Yes | SB.No,
            SB.No,
        )
        if answer == SB.Yes:
            self.safe_restart.confirm_force_stop()
            self.refresh()

    def _on_confirm_rollback(self):
        st = self.safe_restart.status()
        restorable = [a for a in st.rollback_items if a.backup_path is not None]
        if not restorable:
            QMessageBox.information(self, APP_NAME, "No backup files are available to restore.")
            return
        lines = [
            "The worker failed shortly after applying recent changes.",
            "",
            f"Failure: {st.failure_reason}",
            "",
            "Backups that will be restored:",
            *[f"• {a.backup_path.name} -> {a.label}" for a in restorable],
            "",
            "The failed file(s) will be preserved in backups/ for troubleshooting, "
            "and any newer user edits made after the restart will NOT be overwritten.",
            "",
            "Restore the backup(s) now?",
        ]
        if QMessageBox.question(
            self,
            f"{APP_NAME} - Restore Backup",
            "\n".join(lines),
            SB.Yes | SB.No,
            SB.No,
        ) != SB.Yes:
            return

        report = self.safe_restart.confirm_rollback()
        summary = []
        if report.restored:
            summary.append("Restored: " + ", ".join(f"{t.name} <- {b.name}" for t, b in report.restored))
        if report.preserved_failed:
            summary.append("Preserved failed file(s): " + ", ".join(p.name for p in report.preserved_failed))
        if report.skipped_modified:
            summary.append(
                "Skipped (newer user changes preserved): "
                + ", ".join(p.name for p in report.skipped_modified)
            )
        if report.skipped_no_backup:
            summary.append("Skipped (no prior backup): " + ", ".join(p.name for p in report.skipped_no_backup))

        self.env_tab.reload()
        self.files_tab.refresh_sync()
        self.refresh()
        QMessageBox.information(self, f"{APP_NAME} - Rollback Result", "\n".join(summary) or "Done.")

    def _on_dismiss_rollback(self):
        self.safe_restart.dismiss_rollback()
        self.refresh()

    def refresh(self):
        snap = self.ctl.snapshot()
        rst = self.safe_restart.status()
        ust = self.update_service.status()

        self.dashboard.refresh(snap, restart_status=rst, update_status=ust)
        self.automation_page.refresh(snap, restart_status=rst)
        self.restart_banner.update_status(rst)
        self.downloads_tab.sync_access_state(snap.system_id)
        self.explorer_page.sync_access_state()
        self.security_page.refresh()

        worker_label, worker_tone = STATE_STYLE.get(snap.state.value, ("Stopped", TEXT_SECONDARY))
        if rst.phase in (RestartPhase.STOPPING, RestartPhase.APPLYING, RestartPhase.MONITORING_STARTUP):
            worker_label, worker_tone = "Restart pending", "info"
        elif snap.state == RunState.STOPPED and snap.exit_code not in (None, 0):
            worker_label, worker_tone = "Error", "error"
        access_info = self.access_session.session_info()
        lock_label = (
            "Master Access" if access_info["has_master"]
            else "Unlocked" if access_info["active"]
            else "Locked"
        )
        self.topbar.set_status(
            worker_label,
            worker_tone,
            snap.system_id,
            lock_label,
            bool(access_info["active"]),
            self.toast_manager.unread_count,
        )
        ver_info = load_version_info(home=self.ctl.paths.home)
        self.sidebar.update_footer(snap.system_id, worker_label, lock_label, ver_info.version)

        tx_busy = rst.phase == RestartPhase.APPLYING
        self.env_tab.set_transaction_busy(tx_busy)
        self.files_tab.set_transaction_busy(tx_busy)

        if rst.applied_count != self._last_applied_count:
            self._last_applied_count = rst.applied_count
            if not self.env_tab.has_unsaved_edits():
                self.env_tab.reload()
            self.files_tab.refresh_sync()
        else:
            self.env_tab.sync_from_disk()

        if rst.phase != RestartPhase.TIMED_OUT:
            self._prompted_timeout = False
        elif not self._prompted_timeout and self.isVisible():
            self._prompted_timeout = True
            box = QMessageBox(self)
            box.setWindowTitle(f"{APP_NAME} - Graceful Stop Timed Out")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(
                f"Graceful stop did not complete within {_fmt_mmss(rst.timeout_s)}.\n"
                "Do you want to continue waiting or force stop?"
            )
            btn_cont = box.addButton("Continue Waiting", QMessageBox.ButtonRole.AcceptRole)
            btn_force = box.addButton("Force Stop...", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("Cancel Restart", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_cont:
                self._on_continue_waiting()
            elif clicked == btn_force:
                self._on_restart_force_stop()
            elif clicked == btn_cancel:
                self._on_cancel_restart()

        if rst.phase != RestartPhase.STARTUP_FAILED:
            self._prompted_startup_failed = False
        elif not self._prompted_startup_failed and self.isVisible():
            self._prompted_startup_failed = True
            if any(a.backup_path is not None for a in rst.rollback_items):
                self._on_confirm_rollback()

        self._last_restart_phase = rst.phase

    def _tick(self):
        text = self.ctl.poll()
        if text:
            self.terminal.append(text)
        self.safe_restart.tick()
        self.env_tab.sync_access_state()
        snap = self.ctl.snapshot()
        self.downloads_tab.sync_access_state(snap.system_id)
        self.explorer_page.sync_access_state()
        run_id = getattr(self.ctl, "_info", {}).get("run_id", "") if hasattr(self.ctl, "_info") else ""
        self.crops_cleanup.sync_worker(snap.state, snap.system_id, run_id)
        self.deeds_tab.poll_changes()
        self._tick_n += 1
        rst = self.safe_restart.status()
        if self._tick_n % 2 == 0 or text or rst.phase != RestartPhase.IDLE:
            self.refresh()
        if self._tick_n % 120 == 0 and self.update_service.should_auto_check():
            self.updates_tab.check_updates_async(force=False)

    def closeEvent(self, event):
        if not self._updating_restarting and self.ctl.state != RunState.STOPPED:
            answer = QMessageBox.question(
                self, APP_NAME,
                "The automation is still running. Closing this window does NOT stop it; "
                "reopen the app to monitor or stop it.\n\nClose the window?",
                SB.Yes | SB.No, SB.No,
            )
            if answer != SB.Yes:
                event.ignore()
                return
        self.access_session.lock()
        self.env_tab.sync_access_state()
        self.explorer_page.sync_access_state()
        self.retention_service.stop()
        self.crops_cleanup.shutdown()
        self.deeds_tab.shutdown()
        self.downloads_tab.shutdown()
        self.automation_page.shutdown()
        self.terminal.shutdown()
        self.logs_page.shutdown()
        self.files_tab.shutdown()
        self.updates_tab.shutdown()
        self.safe_restart.shutdown()
        event.accept()
