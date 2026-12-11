from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QFormLayout, QHBoxLayout, QLabel,
    QMessageBox, QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from ...core.preferences import (
    ACCENT_PALETTE, PreferencesService, THEME_PALETTE, UserPreferences, VALID_PAGE_SIZES,
)
from ...core.paths import APP_NAME
from ...core.data_location import (
    APP_FOLDER_MODE, DEFAULT_FOLDER_MODE, DataLocationService,
)


class SettingsPage(QWidget):
    """Edits desktop preferences stored separately from automation configuration."""

    def __init__(
        self,
        preferences_service: PreferencesService,
        on_preferences_changed=None,
        app_info: str = "",
        data_location_service: DataLocationService | None = None,
        current_data_home=None,
        can_change_data_location=None,
        data_location_enabled: bool = True,
    ):
        super().__init__()
        self.preferences_service = preferences_service
        self.on_preferences_changed = on_preferences_changed
        self.data_location_service = data_location_service
        self.current_data_home = current_data_home
        self.can_change_data_location = can_change_data_location
        self.data_location_enabled = data_location_enabled
        self._saved = preferences_service.load()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(20, 16, 20, 0)
        content_layout.setSpacing(14)
        root.addWidget(scroll, 1)
        scroll.setWidget(content)

        self.theme_combo = QComboBox()
        self.theme_combo.setMaximumWidth(320)
        for name, key in THEME_PALETTE:
            self.theme_combo.addItem(name, key)

        self.accent_combo = QComboBox()
        self.accent_combo.setMaximumWidth(280)
        for name, color, _hover in ACCENT_PALETTE:
            self.accent_combo.addItem(name, color)

        self.sidebar_collapsed = QCheckBox("Start with the navigation sidebar collapsed")
        self.notifications_enabled = QCheckBox("Enable in-app notifications")
        self.worker_notifications = QCheckBox("Notify me when worker state changes")
        self.auto_updates = QCheckBox("Check for updates when the application starts")
        self.terminal_follow = QCheckBox("Follow the latest terminal output")
        self.terminal_font = QSpinBox()
        self.terminal_font.setMaximumWidth(140)
        self.terminal_font.setRange(8, 16)
        self.terminal_font.setSuffix(" pt")
        self.page_size = QComboBox()
        self.page_size.setMaximumWidth(220)
        for size in VALID_PAGE_SIZES:
            self.page_size.addItem(f"{size} rows", size)

        visual_card = self._card("Appearance")
        visual_form = QFormLayout()
        visual_form.setHorizontalSpacing(24)
        visual_form.setVerticalSpacing(10)
        visual_form.addRow("UI color theme", self.theme_combo)
        visual_form.addRow("Accent color", self.accent_combo)
        visual_card.layout().addLayout(visual_form)
        content_layout.addWidget(visual_card)

        behavior_card = self._card("Application Behavior")
        behavior_layout = QVBoxLayout()
        behavior_layout.setSpacing(8)
        for checkbox in (
            self.sidebar_collapsed,
            self.notifications_enabled,
            self.worker_notifications,
            self.auto_updates,
        ):
            behavior_layout.addWidget(checkbox)
        behavior_card.layout().addLayout(behavior_layout)
        content_layout.addWidget(behavior_card)

        data_card = self._card("Data Storage")
        self.data_location_combo = QComboBox()
        self.data_location_combo.addItem("Inside the application folder", APP_FOLDER_MODE)
        self.data_location_combo.addItem("Default user data folder", DEFAULT_FOLDER_MODE)
        self.data_location_path = QLabel(str(current_data_home or ""), objectName="muted")
        self.data_location_path.setWordWrap(True)
        self.data_location_save = QPushButton("Apply Data Location")
        data_description = QLabel(
            "All runtime files: environment settings, workbooks, downloads, logs, backups, and updates."
        )
        data_description.setWordWrap(True)
        data_card.layout().addWidget(data_description)
        data_card.layout().addWidget(self.data_location_combo)
        data_card.layout().addWidget(self.data_location_path)
        data_card.layout().addWidget(self.data_location_save)
        content_layout.addWidget(data_card)
        if self.data_location_service is not None:
            mode = (
                self.data_location_service.load_mode()
                if self.data_location_enabled
                else APP_FOLDER_MODE
            )
            self.data_location_combo.setCurrentIndex(
                max(0, self.data_location_combo.findData(mode))
            )
        self.data_location_save.clicked.connect(self._change_data_location)
        self.data_location_combo.currentIndexChanged.connect(self._update_data_location_state)
        self._update_data_location_state()

        usability_card = self._card("Terminal and Tables")
        usability_form = QFormLayout()
        usability_form.setHorizontalSpacing(24)
        usability_form.setVerticalSpacing(10)
        usability_form.addRow("Default table page size", self.page_size)
        usability_form.addRow("Terminal font size", self.terminal_font)
        usability_form.addRow("", self.terminal_follow)
        usability_card.layout().addLayout(usability_form)
        content_layout.addWidget(usability_card)

        info_card = self._card("Application Information")
        info_label = QLabel(app_info or APP_NAME, objectName="muted")
        info_label.setWordWrap(True)
        info_card.layout().addWidget(info_label)
        content_layout.addWidget(info_card)
        content_layout.addStretch(1)

        footer = QHBoxLayout()
        footer.setContentsMargins(20, 8, 20, 16)
        self.unsaved_label = QLabel("", objectName="muted")
        footer.addWidget(self.unsaved_label, 1)
        self.reset_button = QPushButton("Reset")
        self.save_button = QPushButton("Save Preferences", objectName="primary")
        footer.addWidget(self.reset_button)
        footer.addWidget(self.save_button)
        root.addLayout(footer)

        self._set_controls(self._saved)
        self.theme_combo.currentIndexChanged.connect(self._update_dirty_state)
        self.accent_combo.currentIndexChanged.connect(self._update_dirty_state)
        self.page_size.currentIndexChanged.connect(self._update_dirty_state)
        self.terminal_font.valueChanged.connect(self._update_dirty_state)
        for checkbox in (
            self.sidebar_collapsed,
            self.notifications_enabled,
            self.worker_notifications,
            self.auto_updates,
            self.terminal_follow,
        ):
            checkbox.toggled.connect(self._update_dirty_state)
        self.reset_button.clicked.connect(self._reset)
        self.save_button.clicked.connect(self.save)
        self._update_dirty_state()

    def _update_data_location_state(self, *_args) -> None:
        if self.data_location_service is None or not self.data_location_enabled:
            self.data_location_combo.setEnabled(False)
            self.data_location_save.setEnabled(False)
            self.data_location_path.setText(str(self.current_data_home or ""))
            if not self.data_location_enabled:
                self.data_location_combo.setToolTip(
                    "Installed builds can choose between the install folder and the default user data folder."
                )
            return
        selected_mode = self.data_location_combo.currentData()
        current_mode = self.data_location_service.load_mode()
        pending = selected_mode != current_mode
        can_change = self.can_change_data_location is None or self.can_change_data_location()
        self.data_location_save.setEnabled(pending and can_change)
        self.data_location_path.setText(
            str(self.data_location_service.home_for_mode(selected_mode))
        )
        self.data_location_save.setToolTip(
            "Stop the automation workflow before changing its data folder."
            if not can_change else ""
        )

    def _change_data_location(self) -> None:
        if self.data_location_service is None or self.current_data_home is None:
            return
        if self.can_change_data_location is not None and not self.can_change_data_location():
            QMessageBox.warning(self, APP_NAME, "Stop the automation workflow before changing its data folder.")
            self._update_data_location_state()
            return
        mode = str(self.data_location_combo.currentData())
        answer = QMessageBox.question(
            self,
            f"{APP_NAME} - Change Data Location",
            "Copy existing runtime files to the selected folder? The current files will be kept as a backup. "
            "Automation must be restarted before it uses the new folder.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            target, result = self.data_location_service.change_mode(mode, self.current_data_home)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not change the data location: {exc}")
            return
        self.current_data_home = target
        self.data_location_path.setText(str(target))
        self.data_location_combo.setEnabled(False)
        self.data_location_save.setEnabled(False)
        detail = f"Copied {result.copied_files} file(s)."
        if result.preserved_conflicts:
            detail += (
                f" {result.preserved_conflicts} conflicting file(s) were preserved under "
                "migration-backups in the selected folder."
            )
        QMessageBox.information(
            self,
            APP_NAME,
            f"Data location saved to:\n{target}\n\n{detail}\nRestart Automation to use it.",
        )

    @staticmethod
    def _card(title: str) -> QFrame:
        card = QFrame(objectName="card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)
        layout.addWidget(QLabel(title, objectName="section_title"))
        return card

    def _set_controls(self, prefs: UserPreferences) -> None:
        theme_index = self.theme_combo.findData(prefs.ui_theme)
        self.theme_combo.setCurrentIndex(max(0, theme_index))
        accent_index = self.accent_combo.findData(prefs.accent_color)
        self.accent_combo.setCurrentIndex(max(0, accent_index))
        self.sidebar_collapsed.setChecked(prefs.sidebar_collapsed)
        self.notifications_enabled.setChecked(prefs.notifications_enabled)
        self.worker_notifications.setChecked(prefs.toast_worker_events)
        self.auto_updates.setChecked(prefs.auto_check_updates_on_start)
        self.terminal_follow.setChecked(prefs.terminal_follow_output)
        self.terminal_font.setValue(prefs.terminal_font_size)
        page_index = self.page_size.findData(prefs.default_page_size)
        self.page_size.setCurrentIndex(max(0, page_index))

    def _current_preferences(self) -> UserPreferences:
        return UserPreferences(
            accent_color=str(self.accent_combo.currentData()),
            ui_theme=str(self.theme_combo.currentData()),
            sidebar_collapsed=self.sidebar_collapsed.isChecked(),
            notifications_enabled=self.notifications_enabled.isChecked(),
            toast_worker_events=self.worker_notifications.isChecked(),
            auto_check_updates_on_start=self.auto_updates.isChecked(),
            default_page_size=int(self.page_size.currentData()),
            terminal_follow_output=self.terminal_follow.isChecked(),
            terminal_font_size=self.terminal_font.value(),
            last_page=self._saved.last_page,
        ).normalized()

    def _update_dirty_state(self, *_args) -> None:
        dirty = self._current_preferences() != self._saved
        self.unsaved_label.setText("Unsaved changes" if dirty else "All changes saved")
        self.save_button.setEnabled(dirty)

    def _reset(self) -> None:
        self._set_controls(UserPreferences())
        self._update_dirty_state()

    def set_last_page(self, page_key: str) -> None:
        self._saved.last_page = page_key
        self._update_dirty_state()

    def save(self) -> None:
        candidate = self._current_preferences()
        if candidate == self._saved:
            return
        try:
            saved = self.preferences_service.save(candidate)
        except OSError as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not save preferences: {exc}")
            return
        self._saved = saved
        self._update_dirty_state()
        if self.on_preferences_changed:
            self.on_preferences_changed(saved)
