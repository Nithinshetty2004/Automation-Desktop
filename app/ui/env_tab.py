from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFrame,
    QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from ..core.access import AccessSession, Level
from ..core.controller import RunState
from ..core.env_service import (
    CHROME_RESTART_KEYS,
    AuthorizationError,
    EnvChange,
    EnvDocument,
    EnvService,
    EnvValidationError,
    ExternalModificationError,
    FieldSpec,
    FieldType,
    is_secret_key,
    validate_field,
)
from ..core.paths import APP_NAME
from ..core.safe_restart import RestartPhase, SafeRestartService
from .components import SearchField

SB = QMessageBox.StandardButton

# Optional known keys surfaced even when not yet present in .env / .env.example
OPTIONAL_DISPLAY_KEYS = (
    "DEED_NO",
    "CONTINUE_AFTER_DEED",
    "ON_VOLUME_FAILURE",
    "DEBUG_PORT",
    "CHROME_PROFILE_DIR",
    "CHROME_PATH",
)


class _ScrollSafeComboBox(QComboBox):
    """Combo box that requires explicit focus before responding to mouse-wheel events."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:
        if not self.hasFocus():
            event.ignore()
            return
        super().wheelEvent(event)


class _ScrollSafeSpinBox(QSpinBox):
    """Spin box that requires explicit focus before responding to mouse-wheel events."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:
        if not self.hasFocus():
            event.ignore()
            return
        super().wheelEvent(event)


class _ScrollSafeDoubleSpinBox(QDoubleSpinBox):
    """Double spin box that requires explicit focus before responding to mouse-wheel events."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event) -> None:
        if not self.hasFocus():
            event.ignore()
            return
        super().wheelEvent(event)


class _UnfocusedWheelFilter(QObject):
    """Guards QComboBox / QSpinBox / QDoubleSpinBox controls inside a scroll area."""

    def __init__(self, scroll_area: QScrollArea | None = None, parent=None):
        super().__init__(parent)
        self._scroll_area = scroll_area

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.Wheel
            and isinstance(watched, (QComboBox, QSpinBox, QDoubleSpinBox))
            and not watched.hasFocus()
        ):
            event.ignore()
            if self._scroll_area is not None:
                QApplication.sendEvent(self._scroll_area, event)
            return True
        return super().eventFilter(watched, event)


@dataclass
class FieldRow:
    key: str
    spec: FieldSpec | None
    widget: QWidget
    error_label: QLabel
    in_env_originally: bool
    initial_value: str
    is_secret: bool = False
    is_system_id: bool = False
    is_gemini_key: bool = False
    toggle_btn: QPushButton | None = None
    copy_btn: QPushButton | None = None
    clear_btn: QPushButton | None = None
    default_btn: QPushButton | None = None
    lock_badge: QLabel | None = None
    lock_btn: QPushButton | None = None
    remove_btn: QPushButton | None = None
    touched_by_user: bool = False
    marked_for_removal: bool = False
    group_name: str = ""
    search_text: str = ""
    row_widgets: tuple[QWidget, ...] = ()

    def current_value(self) -> str:
        if isinstance(self.widget, QCheckBox):
            return "true" if self.widget.isChecked() else "false"
        if isinstance(self.widget, QComboBox):
            data = self.widget.currentData()
            if data is not None:
                return str(data).strip()
            return self.widget.currentText().strip()
        if isinstance(self.widget, QLineEdit):
            return self.widget.text()
        return ""

    def set_value(self, value: str) -> None:
        if isinstance(self.widget, QCheckBox):
            self.widget.setChecked(str(value).strip().lower() in ("1", "true", "yes"))
        elif isinstance(self.widget, QComboBox):
            target = str(value).strip()
            idx = self.widget.findData(target)
            if idx < 0:
                idx = self.widget.findText(target)
            if idx >= 0:
                self.widget.setCurrentIndex(idx)
            else:
                self.widget.setCurrentText(target)
        elif isinstance(self.widget, QLineEdit):
            self.widget.setText(value)


class EnvPreviewDialog(QDialog):
    """Confirmation dialog showing a preview of .env changes before saving."""

    def __init__(
        self,
        changes: list[EnvChange],
        will_restart_worker: bool,
        waiting_manual: bool,
        will_restart_chrome: bool,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} - Confirm .env Changes")
        self.resize(560, 380)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        intro = QLabel("Review the changes to be written to .env:")
        intro.setWordWrap(True)
        root.addWidget(intro)

        preview = QPlainTextEdit()
        preview.setReadOnly(True)
        preview.setPlainText("\n".join(c.display_line() for c in changes))
        root.addWidget(preview, 1)

        notes: list[str] = ["A verified timestamped backup of .env will be created before saving."]
        if waiting_manual:
            notes.append(
                "The worker is waiting for manual submission. Changes will be queued and applied "
                "only after you click Continue and the worker exits."
            )
        elif will_restart_worker:
            notes.append(
                "The worker is running. Safe Restart will request a graceful stop, apply changes "
                "after the worker exits, and restart it automatically."
            )
        else:
            notes.append("The worker is stopped and will remain stopped after saving.")
        if will_restart_chrome:
            notes.append(
                "Chrome settings (DEBUG_PORT / CHROME_PROFILE_DIR / CHROME_PATH) changed: "
                "the automation Chrome session will be restarted."
            )

        note_lbl = QLabel("\n".join(f"• {n}" for n in notes), objectName="muted")
        note_lbl.setWordWrap(True)
        root.addWidget(note_lbl)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Confirm && Save")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)


class AddEnvVarDialog(QDialog):
    """Small dialog to add an extra/unknown variable to the Env editor."""

    def __init__(self, existing_keys: set[str], parent=None):
        super().__init__(parent)
        self.existing_keys = existing_keys
        self.setWindowTitle(f"{APP_NAME} - Add Variable")
        self.resize(400, 160)

        layout = QVBoxLayout(self)
        grid = QGridLayout()
        grid.addWidget(QLabel("Key:"), 0, 0)
        self.key_edit = QLineEdit()
        self.key_edit.setPlaceholderText("MY_SETTING")
        grid.addWidget(self.key_edit, 0, 1)
        grid.addWidget(QLabel("Value:"), 1, 0)
        self.val_edit = QLineEdit()
        grid.addWidget(self.val_edit, 1, 1)
        layout.addLayout(grid)

        self.err_lbl = QLabel("", objectName="error")
        layout.addWidget(self.err_lbl)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_ok(self) -> None:
        key = self.key_edit.text().strip()
        if not key or any(c.isspace() or c in "=#" for c in key):
            self.err_lbl.setText("Enter a valid variable name without spaces, '=', or '#'.")
            return
        if key in self.existing_keys:
            self.err_lbl.setText(f"'{key}' is already in the editor.")
            return
        self.accept()


class EnvTab(QWidget):
    """Editor tab for .env configuration with typed inputs, validation, and SYSTEM_ID protection."""

    _GROUP_ORDER = (
        "Portal Credentials",
        "Automation Behavior",
        "Processing Limits",
        "CAPTCHA",
        "AI / Gemini",
        "Browser Configuration",
        "Advanced Settings",
    )
    _GROUP_DESCRIPTIONS = {
        "Portal Credentials": "Portal sign-in and system identity.",
        "Automation Behavior": "Controls that affect how deeds and volumes are processed.",
        "Processing Limits": "Limits, retry counts, and operation timeouts.",
        "CAPTCHA": "Options for CAPTCHA assistance.",
        "AI / Gemini": "Gemini model and response-cache settings.",
        "Browser Configuration": "Chrome executable, profile, and debugging options.",
        "Advanced Settings": "Paths and less commonly changed runtime options.",
    }

    def __init__(
        self,
        env_service: EnvService,
        safe_restart: SafeRestartService,
        access_session: AccessSession,
        on_after_apply=None,
    ):
        super().__init__()
        self.env_service = env_service
        self.safe_restart = safe_restart
        self.access_session = access_session
        self.on_after_apply = on_after_apply

        self._doc: EnvDocument | None = None
        self._schema: dict[str, FieldSpec] = {}
        self._rows: dict[str, FieldRow] = {}
        self._extra_keys: list[str] = []
        self._group_headers: dict[str, QWidget] = {}
        self._tx_busy = False
        self._saving_in_progress = False

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        # Unified Header & Search Card
        bar_card = QFrame(objectName="card")
        bar_l = QVBoxLayout(bar_card)
        bar_l.setContentsMargins(16, 12, 16, 12)
        bar_l.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.search_input = SearchField("Search settings by name or description...")
        self.search_input.setMinimumWidth(280)
        self.chk_show_all = QCheckBox("Show all code defaults")
        self.btn_reload = QPushButton("Reload")
        self.btn_add = QPushButton("Add Variable...")
        self.btn_save = QPushButton("Save Changes", objectName="primary")
        top.addWidget(self.search_input, 1)
        top.addWidget(self.chk_show_all)
        top.addWidget(self.btn_reload)
        top.addWidget(self.btn_add)
        top.addWidget(self.btn_save)
        bar_l.addLayout(top)

        self.subtitle = QLabel("", objectName="muted")
        self.status_banner = QLabel("", objectName="muted")
        self.status_banner.setWordWrap(True)
        meta_row = QHBoxLayout()
        meta_row.addWidget(self.subtitle, 1)
        meta_row.addWidget(self.status_banner)
        bar_l.addLayout(meta_row)
        root.addWidget(bar_card)

        # Scrollable form card
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self._wheel_guard = _UnfocusedWheelFilter(self.scroll, self)
        self.card = QFrame(objectName="card")
        self.form_layout = QGridLayout(self.card)
        self.form_layout.setContentsMargins(22, 18, 22, 18)
        self.form_layout.setHorizontalSpacing(20)
        self.form_layout.setVerticalSpacing(10)
        self.form_layout.setColumnStretch(0, 0)
        self.form_layout.setColumnStretch(1, 3)
        self.form_layout.setColumnStretch(2, 0)
        self.scroll.setWidget(self.card)
        root.addWidget(self.scroll, 1)

        self.chk_show_all.toggled.connect(self._on_toggle_show_all)
        self.search_input.textChanged.connect(self._apply_search)
        self.btn_reload.clicked.connect(self._on_reload_clicked)
        self.btn_add.clicked.connect(self._on_add_clicked)
        self.btn_save.clicked.connect(self._on_save_clicked)

        self.reload()

    def _clear_form(self) -> None:
        while self.form_layout.count():
            item = self.form_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._rows.clear()

    def _display_keys(self, doc: EnvDocument, schema: dict[str, FieldSpec]) -> list[str]:
        keys = list(doc.ordered_keys)
        for k, spec in schema.items():
            if spec.from_example and k not in keys:
                keys.append(k)
        if "SYSTEM_ID" not in keys:
            keys.append("SYSTEM_ID")
        for k in OPTIONAL_DISPLAY_KEYS:
            if k not in keys:
                keys.append(k)
        if "DEED_NO" in keys and "CONTINUE_AFTER_DEED" in keys:
            keys.remove("CONTINUE_AFTER_DEED")
            keys.insert(keys.index("DEED_NO") + 1, "CONTINUE_AFTER_DEED")
        if self.chk_show_all.isChecked():
            for k in schema:
                if k not in keys:
                    keys.append(k)
        for k in self._extra_keys:
            if k not in keys:
                keys.append(k)
        grouped: dict[str, list[str]] = {name: [] for name in self._GROUP_ORDER}
        for key in keys:
            grouped[self._group_for_key(key)].append(key)
        return [key for group in self._GROUP_ORDER for key in grouped[group]]

    @staticmethod
    def _group_for_key(key: str) -> str:
        if key in {"PORTAL_USERNAME", "PORTAL_PASSWORD", "PORTAL_URL", "SYSTEM_ID"}:
            return "Portal Credentials"
        if key in {
            "AUTO_SUBMIT", "ALLOW_REVIEW_SUBMIT", "LIST_ORDER", "RETRY_NEEDS_REVIEW",
            "ONLY_VOLUMES", "ONLY_YEAR", "DEED_NO", "CONTINUE_AFTER_DEED", "ON_VOLUME_FAILURE",
        }:
            return "Automation Behavior"
        if key in {
            "MAX_DEEDS", "MAX_VOLUMES", "MAX_FAILURES", "MAX_RELOGINS",
            "VOLUME_ATTEMPTS", "NOT_FOUND_ATTEMPTS", "MAX_DEED_ATTEMPTS",
            "SEARCH_INDEX_TIMEOUT_MS", "TIMEOUT_MS", "LOGIN_WAIT_SECONDS",
            "LOGIN_ATTEMPTS", "PROCESSOR_TIMEOUT_SECONDS", "PROCESSOR_ATTEMPTS",
            "THANA_FUZZY_MIN", "THANA_FUZZY_MARGIN",
        }:
            return "Processing Limits"
        if key == "AUTO_CAPTCHA":
            return "CAPTCHA"
        if key.startswith("GEMINI_") or key in {"CACHE_PROMPT", "CACHE_HOURS", "BATCH_CHUNK_SIZE"}:
            return "AI / Gemini"
        if key in {"DEBUG_PORT", "CHROME_PROFILE_DIR", "CHROME_PATH"}:
            return "Browser Configuration"
        return "Advanced Settings"

    def reload(self) -> None:
        self._extra_keys = []
        self._doc = self.env_service.load()
        self._schema = self.env_service.schema()
        self._rebuild_form()
        self.subtitle.setText("Editing environment settings")
        self.status_banner.setText("")
        self.validate_ui()
        self.sync_access_state()
        self._update_buttons()

    def has_unsaved_edits(self) -> bool:
        if self._doc is None:
            return False
        for key, row in self._rows.items():
            if row.in_env_originally:
                if row.marked_for_removal or row.current_value() != row.initial_value:
                    return True
            else:
                if not row.marked_for_removal and row.touched_by_user and row.current_value() != row.initial_value:
                    return True
        return False

    def sync_from_disk(self) -> None:
        if self._doc is None or self._saving_in_progress or self._tx_busy or self.has_unsaved_edits():
            return
        try:
            current = self.env_service.load()
            if current.signature != self._doc.signature:
                self.reload()
        except OSError:
            pass

    def _rebuild_form(self) -> None:
        self._clear_form()
        self._group_headers.clear()
        assert self._doc is not None
        keys = self._display_keys(self._doc, self._schema)

        row_idx = 0
        current_group = ""
        for key in keys:
            group_name = self._group_for_key(key)
            if group_name != current_group:
                header = QWidget()
                header_layout = QVBoxLayout(header)
                header_layout.setContentsMargins(0, 10 if row_idx else 0, 0, 2)
                header_layout.setSpacing(2)
                title = QLabel(group_name, objectName="section_title")
                description = QLabel(self._GROUP_DESCRIPTIONS[group_name], objectName="muted")
                header_layout.addWidget(title)
                header_layout.addWidget(description)
                self.form_layout.addWidget(header, row_idx, 0, 1, 3)
                self._group_headers[group_name] = header
                current_group = group_name
                row_idx += 1

            spec = self._schema.get(key)
            in_env = key in self._doc.values
            if in_env:
                initial = self._doc.values[key]
            elif spec is not None and spec.field_type == FieldType.ENUM:
                initial = ""  # represent unset -> "Default (<code_default>)"
            elif spec is not None:
                initial = spec.default
            else:
                initial = ""

            key_lbl = QLabel(key, objectName="value")
            key_lbl.setMinimumWidth(220)
            if spec and spec.description:
                key_lbl.setToolTip(spec.description)
            if not in_env:
                key_lbl.setText(f"{key} (default)")
                key_lbl.setObjectName("key")

            secret = is_secret_key(key, spec)
            is_sys = (key == "SYSTEM_ID")
            is_gemini = (key == "GEMINI_API_KEY")

            widget, toggle_btn, copy_btn, clear_btn, lock_badge, lock_btn = self._build_control(
                key, spec, initial, secret, is_sys, is_gemini
            )
            default_btn = None
            remove_btn = None
            if (
                not is_sys
                and not is_gemini
                and spec is not None
                and (spec.default != "" or spec.field_type == FieldType.ENUM)
            ):
                default_val_label = spec.default if spec.default != "" else "(empty)"
                default_btn = QPushButton("Default", objectName="small")
                default_btn.setToolTip(f"Reset to code default: {default_val_label}")
            elif spec is None:
                remove_btn = QPushButton("Remove", objectName="small")
                remove_btn.setCheckable(True)
                remove_btn.setToolTip(f"Mark custom variable '{key}' for removal on Save")

            err_lbl = QLabel("", objectName="error")
            err_lbl.setWordWrap(True)
            err_lbl.hide()

            ctrl_wrap = QWidget()
            ctrl_box = QHBoxLayout(ctrl_wrap)
            ctrl_box.setContentsMargins(0, 0, 0, 0)
            ctrl_box.setSpacing(6)
            ctrl_box.addWidget(widget, 1)
            if toggle_btn is not None:
                ctrl_box.addWidget(toggle_btn)
            if copy_btn is not None:
                ctrl_box.addWidget(copy_btn)
            if clear_btn is not None:
                ctrl_box.addWidget(clear_btn)
            if default_btn is not None:
                ctrl_box.addWidget(default_btn)
            if remove_btn is not None:
                ctrl_box.addWidget(remove_btn)
            if lock_badge is not None:
                ctrl_box.addWidget(lock_badge)
            if lock_btn is not None:
                ctrl_box.addWidget(lock_btn)

            row_host = QWidget()
            row_layout = QGridLayout(row_host)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setHorizontalSpacing(14)
            row_layout.setColumnStretch(1, 3)
            row_layout.addWidget(key_lbl, 0, 0, Qt.AlignmentFlag.AlignVCenter)
            row_layout.addWidget(ctrl_wrap, 0, 1)
            row_layout.addWidget(err_lbl, 0, 2)
            row_layout.setColumnStretch(2, 0)
            self.form_layout.addWidget(row_host, row_idx, 0, 1, 3)

            field_row = FieldRow(
                key=key,
                spec=spec,
                widget=widget,
                error_label=err_lbl,
                in_env_originally=in_env,
                initial_value=initial,
                is_secret=secret,
                is_system_id=is_sys,
                is_gemini_key=is_gemini,
                toggle_btn=toggle_btn,
                copy_btn=copy_btn,
                clear_btn=clear_btn,
                default_btn=default_btn,
                lock_badge=lock_badge,
                lock_btn=lock_btn,
                remove_btn=remove_btn,
                touched_by_user=(key in self._extra_keys),
                group_name=group_name,
                search_text=" ".join(
                    (key, spec.description if spec is not None else "")
                ).casefold(),
                row_widgets=(row_host,),
            )
            if default_btn is not None:
                default_btn.clicked.connect(lambda _=False, r=field_row: self._reset_row_to_default(r))
            if remove_btn is not None:
                remove_btn.toggled.connect(lambda checked, r=field_row: self._on_toggle_remove_row(r, checked))
            self._rows[key] = field_row
            self._wire_change_signals(field_row)
            row_idx += 1

        self.no_search_results = QLabel("No settings match your search.", objectName="muted")
        self.no_search_results.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_search_results.setMinimumHeight(72)
        self.form_layout.addWidget(self.no_search_results, row_idx, 0, 1, 3)
        self.form_layout.setRowStretch(row_idx + 1, 1)
        self.form_layout.setColumnStretch(1, 3)
        self.form_layout.setColumnStretch(2, 0)
        for cls in (QComboBox, QSpinBox, QDoubleSpinBox):
            for ctrl in self.card.findChildren(cls):
                ctrl.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                if not isinstance(ctrl, (_ScrollSafeComboBox, _ScrollSafeSpinBox, _ScrollSafeDoubleSpinBox)):
                    ctrl.installEventFilter(self._wheel_guard)
        self._apply_search(self.search_input.text())

    def _apply_search(self, text: str = "") -> None:
        term = text.strip().casefold()
        visible_groups: set[str] = set()
        for row in self._rows.values():
            matches = not term or term in row.search_text or term in row.group_name.casefold()
            for widget in row.row_widgets:
                widget.setVisible(matches)
            if matches:
                visible_groups.add(row.group_name)
        for name, header in self._group_headers.items():
            header.setVisible(name in visible_groups)
        if hasattr(self, "no_search_results"):
            self.no_search_results.setVisible(not visible_groups)

    def _build_control(
        self,
        key: str,
        spec: FieldSpec | None,
        initial: str,
        secret: bool,
        is_sys: bool,
        is_gemini: bool = False,
    ):
        toggle_btn = None
        copy_btn = None
        clear_btn = None
        lock_badge = None
        lock_btn = None
        ft = spec.field_type if spec else FieldType.STR

        if ft == FieldType.BOOL:
            cb = QCheckBox()
            if key == "CONTINUE_AFTER_DEED":
                cb.setText("Continue normal worklist after specific deed is submitted")
            cb.setChecked(initial.strip().lower() in ("1", "true", "yes"))
            return cb, None, None, None, None, None

        if ft == FieldType.ENUM and spec is not None:
            combo = _ScrollSafeComboBox()
            if spec.default:
                combo.addItem(f"Default ({spec.default})", "")
            for choice in spec.choices:
                combo.addItem(choice, choice)
            if initial and initial not in spec.choices:
                combo.addItem(initial, initial)
            idx = combo.findData(initial)
            if idx < 0:
                idx = combo.findText(initial)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            return combo, None, None, None, None, None

        edit = QLineEdit()
        edit.setText(initial)
        if spec and spec.description:
            edit.setPlaceholderText(spec.description)

        if secret:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            toggle_btn = QPushButton("Show", objectName="small")
            toggle_btn.setCheckable(True)
            if is_gemini:
                toggle_btn.toggled.connect(
                    lambda checked, e=edit, b=toggle_btn: self._on_gemini_show_toggled(e, b, checked)
                )
            else:
                toggle_btn.toggled.connect(
                    lambda checked, e=edit, b=toggle_btn: self._toggle_secret(e, b, checked)
                )

        if is_gemini:
            has_existing = bool(initial.strip())
            edit.setReadOnly(has_existing)
            copy_btn = QPushButton("Copy", objectName="small")
            copy_btn.clicked.connect(self._on_gemini_copy_clicked)
            clear_btn = QPushButton("Clear", objectName="small")
            clear_btn.clicked.connect(self._on_gemini_clear_clicked)
            lock_badge = QLabel("Locked", objectName="badge_locked")
            lock_btn = QPushButton("Unlock...", objectName="small")
            lock_btn.clicked.connect(self._on_gemini_lock_clicked)

        if is_sys:
            edit.setReadOnly(True)
            lock_badge = QLabel("Locked", objectName="badge_locked")
            lock_btn = QPushButton("Unlock...", objectName="small")
            lock_btn.clicked.connect(self._on_system_lock_clicked)

        return edit, toggle_btn, copy_btn, clear_btn, lock_badge, lock_btn

    @staticmethod
    def _toggle_secret(edit: QLineEdit, btn: QPushButton, checked: bool) -> None:
        edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        btn.setText("Hide" if checked else "Show")

    def _current_system_id(self) -> str:
        if self._doc is not None and self._doc.values.get("SYSTEM_ID", "").strip():
            return self._doc.values["SYSTEM_ID"].strip()
        row = self._rows.get("SYSTEM_ID")
        if row is not None and row.initial_value.strip():
            return row.initial_value.strip()
        return ""

    def _ensure_gemini_access(self, action_label: str = "access GEMINI_API_KEY") -> bool:
        if self.access_session.has(Level.SYSTEM):
            self.access_session.touch()
            return True
        sid = self._current_system_id()
        hint = (
            f"Enter System Access Key ({sid}) or Master Access Key to {action_label}:"
            if sid
            else f"Enter Master Access Key to {action_label}:"
        )
        code, ok = QInputDialog.getText(
            self,
            f"{APP_NAME} - GEMINI_API_KEY Access",
            hint,
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return False
        if not self.access_session.unlock(Level.SYSTEM, code, system_id=sid or None):
            QMessageBox.warning(self, APP_NAME, "Invalid System Access Key or Master Access Key.")
            self.sync_access_state()
            return False
        self.sync_access_state()
        return True

    def _on_gemini_show_toggled(self, edit: QLineEdit, btn: QPushButton, checked: bool) -> None:
        row = self._rows.get("GEMINI_API_KEY")
        has_existing = bool(row and row.initial_value.strip())
        if checked and has_existing and not self.access_session.has(Level.SYSTEM):
            if not self._ensure_gemini_access("reveal the Gemini API key"):
                btn.blockSignals(True)
                btn.setChecked(False)
                btn.setText("Show")
                btn.blockSignals(False)
                edit.setEchoMode(QLineEdit.EchoMode.Password)
                return
        if checked and self.access_session.has(Level.SYSTEM):
            self.access_session.touch()
        self._toggle_secret(edit, btn, checked)

    def _on_gemini_copy_clicked(self) -> None:
        row = self._rows.get("GEMINI_API_KEY")
        if row is None or not isinstance(row.widget, QLineEdit):
            return
        if not self._ensure_gemini_access("copy the Gemini API key"):
            return
        value = row.widget.text()
        if not value:
            QMessageBox.information(self, APP_NAME, "GEMINI_API_KEY is currently empty.")
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(value)
        self.status_banner.setText("Copied GEMINI_API_KEY to clipboard.")
        self.status_banner.setObjectName("ok")
        self.status_banner.style().unpolish(self.status_banner)
        self.status_banner.style().polish(self.status_banner)

    def _on_gemini_clear_clicked(self) -> None:
        row = self._rows.get("GEMINI_API_KEY")
        if row is None or not isinstance(row.widget, QLineEdit):
            return
        has_existing = bool(row.initial_value.strip())
        if has_existing and not self._ensure_gemini_access("clear the Gemini API key"):
            return
        if self.access_session.has(Level.SYSTEM):
            self.access_session.touch()
        row.widget.setText("")
        row.touched_by_user = True
        self._validate_row(row)
        self._update_buttons()

    def _on_gemini_lock_clicked(self) -> None:
        if self.access_session.has(Level.SYSTEM):
            self.access_session.lock()
            self.sync_access_state()
            self._update_buttons()
            return
        if self._ensure_gemini_access("unlock GEMINI_API_KEY"):
            row = self._rows.get("GEMINI_API_KEY")
            if row and isinstance(row.widget, QLineEdit):
                row.widget.setFocus()

    def _wire_change_signals(self, row: FieldRow) -> None:
        def _on_edited(*_):
            row.touched_by_user = True
            if row.is_system_id and self.access_session.has(Level.ADMIN):
                self.access_session.touch()
            if row.is_gemini_key and self.access_session.has(Level.SYSTEM):
                self.access_session.touch()
            self._validate_row(row)
            self._update_buttons()

        if isinstance(row.widget, QCheckBox):
            row.widget.stateChanged.connect(_on_edited)
        elif isinstance(row.widget, QComboBox):
            row.widget.currentIndexChanged.connect(_on_edited)
        elif isinstance(row.widget, QLineEdit):
            row.widget.textChanged.connect(_on_edited)

    def _reset_row_to_default(self, row: FieldRow) -> None:
        if row.spec is None:
            return
        target = "" if row.spec.field_type == FieldType.ENUM and row.spec.default else row.spec.default
        row.set_value(target)
        row.touched_by_user = True
        self._validate_row(row)
        self._update_buttons()

    def _on_toggle_remove_row(self, row: FieldRow, checked: bool) -> None:
        row.marked_for_removal = bool(checked)
        row.touched_by_user = True
        row.widget.setEnabled(not checked)
        if row.remove_btn is not None:
            row.remove_btn.setText("Undo" if checked else "Remove")
        self._validate_row(row)
        self._update_buttons()

    def _on_toggle_show_all(self) -> None:
        if self._doc is None:
            return
        saved_state = {k: (r.current_value(), r.touched_by_user) for k, r in self._rows.items()}
        self._rebuild_form()
        for k, (val, touched) in saved_state.items():
            if k in self._rows and (touched or self._rows[k].in_env_originally):
                self._rows[k].widget.blockSignals(True)
                self._rows[k].set_value(val)
                self._rows[k].widget.blockSignals(False)
                self._rows[k].touched_by_user = touched
        self.validate_ui()
        self.sync_access_state()
        self._update_buttons()

    def _validate_row(self, row: FieldRow) -> str | None:
        val = row.current_value()
        if row.marked_for_removal:
            err = None
        elif not row.in_env_originally and not row.touched_by_user:
            err = None
        elif row.spec is not None and row.spec.field_type == FieldType.ENUM and val == "":
            err = None  # "Default (<code_default>)" -> removes/omits key so code default applies
        elif row.spec is not None:
            err = validate_field(row.spec, val)
        else:
            err = "Multi-line values are not supported." if ("\n" in val or "\r" in val) else None

        row.error_label.setText(err or "")
        row.error_label.setVisible(bool(err))
        if isinstance(row.widget, QLineEdit):
            invalid_flag = bool(err)
            if row.widget.property("invalid") != invalid_flag:
                row.widget.setProperty("invalid", invalid_flag)
                row.widget.style().unpolish(row.widget)
                row.widget.style().polish(row.widget)
        return err

    def validate_ui(self) -> dict[str, str]:
        errors: dict[str, str] = {}
        for key, row in self._rows.items():
            err = self._validate_row(row)
            if err:
                errors[key] = err
        return errors

    def _candidate_values_and_removed(self) -> tuple[dict[str, str], set[str]]:
        values: dict[str, str] = {}
        removed: set[str] = set()
        for key, row in self._rows.items():
            if row.marked_for_removal:
                if row.in_env_originally:
                    removed.add(key)
                continue
            val = row.current_value()
            if row.spec is not None and row.spec.field_type == FieldType.ENUM and val == "":
                if row.in_env_originally:
                    removed.add(key)
                continue
            if row.in_env_originally or row.touched_by_user:
                values[key] = val
        return values, removed

    def _candidate_values(self) -> dict[str, str]:
        values, _ = self._candidate_values_and_removed()
        return values

    def sync_access_state(self) -> None:
        row = self._rows.get("SYSTEM_ID")
        if row is not None and isinstance(row.widget, QLineEdit):
            unlocked = self.access_session.has(Level.ADMIN) and not self._tx_busy
            was_unlocked = not row.widget.isReadOnly()

            row.widget.setReadOnly(not unlocked)
            if row.lock_badge is not None:
                row.lock_badge.setText("Unlocked" if unlocked else "Locked")
                new_name = "badge_unlocked" if unlocked else "badge_locked"
                if row.lock_badge.objectName() != new_name:
                    row.lock_badge.setObjectName(new_name)
                    row.lock_badge.style().unpolish(row.lock_badge)
                    row.lock_badge.style().polish(row.lock_badge)
            if row.lock_btn is not None:
                row.lock_btn.setText("Lock" if unlocked else "Unlock...")
                row.lock_btn.setEnabled(not self._tx_busy)

            # If session timed out or locked while edits were pending, revert unauthorized edit
            if was_unlocked and not unlocked and row.current_value() != row.initial_value:
                row.widget.blockSignals(True)
                row.widget.setText(row.initial_value)
                row.widget.blockSignals(False)
                self._validate_row(row)

        gem = self._rows.get("GEMINI_API_KEY")
        if gem is not None and isinstance(gem.widget, QLineEdit):
            has_existing = bool(gem.initial_value.strip())
            unlocked = self.access_session.has(Level.SYSTEM) and not self._tx_busy
            was_unlocked = not gem.widget.isReadOnly()

            gem.widget.setReadOnly(self._tx_busy or (has_existing and not unlocked))
            if gem.lock_badge is not None:
                if unlocked:
                    gem.lock_badge.setText("Unlocked")
                    badge_name = "badge_unlocked"
                elif not has_existing:
                    gem.lock_badge.setText("First Entry")
                    badge_name = "badge_locked"
                else:
                    gem.lock_badge.setText("Locked")
                    badge_name = "badge_locked"
                if gem.lock_badge.objectName() != badge_name:
                    gem.lock_badge.setObjectName(badge_name)
                    gem.lock_badge.style().unpolish(gem.lock_badge)
                    gem.lock_badge.style().polish(gem.lock_badge)
            if gem.lock_btn is not None:
                gem.lock_btn.setText("Lock" if unlocked else "Unlock...")
                gem.lock_btn.setEnabled(not self._tx_busy)
            if gem.copy_btn is not None:
                gem.copy_btn.setEnabled(not self._tx_busy)
            if gem.clear_btn is not None:
                gem.clear_btn.setEnabled(not self._tx_busy)

            # Immediately mask & revert unauthorized pending changes on lock / expiration / logout
            if not unlocked and has_existing:
                if gem.widget.echoMode() != QLineEdit.EchoMode.Password:
                    gem.widget.setEchoMode(QLineEdit.EchoMode.Password)
                if gem.toggle_btn is not None and (gem.toggle_btn.isChecked() or gem.toggle_btn.text() != "Show"):
                    gem.toggle_btn.blockSignals(True)
                    gem.toggle_btn.setChecked(False)
                    gem.toggle_btn.setText("Show")
                    gem.toggle_btn.blockSignals(False)
                if was_unlocked and gem.current_value() != gem.initial_value:
                    gem.widget.blockSignals(True)
                    gem.widget.setText(gem.initial_value)
                    gem.widget.blockSignals(False)
                    self._validate_row(gem)

    def _on_system_lock_clicked(self) -> None:
        if self.access_session.has(Level.ADMIN):
            self.access_session.lock()
            self.sync_access_state()
            self._update_buttons()
            return

        code, ok = QInputDialog.getText(
            self,
            f"{APP_NAME} - Unlock SYSTEM_ID",
            "Enter Admin Access Code or Master Access Key:",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return
        if not self.access_session.unlock(Level.ADMIN, code):
            QMessageBox.warning(self, APP_NAME, "Invalid Admin Access Code or Master Access Key.")
            self.sync_access_state()
            return
        self.sync_access_state()
        row = self._rows.get("SYSTEM_ID")
        if row and isinstance(row.widget, QLineEdit):
            row.widget.setFocus()

    def _on_reload_clicked(self) -> None:
        if self.has_unsaved_edits():
            if QMessageBox.question(
                self,
                APP_NAME,
                "Discard unsaved changes and reload .env from disk?",
                SB.Yes | SB.No,
                SB.No,
            ) != SB.Yes:
                return
        self.reload()

    def _on_add_clicked(self) -> None:
        dlg = AddEnvVarDialog(set(self._rows.keys()), parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        assert self._doc is not None
        key = dlg.key_edit.text().strip()
        val = dlg.val_edit.text()
        current = self._candidate_values()
        current[key] = val
        self._extra_keys.append(key)
        # Preserve current unsaved entries while rebuilding
        saved_touched = {k: (r.current_value(), r.touched_by_user) for k, r in self._rows.items()}
        self._rebuild_form()
        for k, (v, touched) in saved_touched.items():
            if k in self._rows:
                self._rows[k].widget.blockSignals(True)
                self._rows[k].set_value(v)
                self._rows[k].widget.blockSignals(False)
                self._rows[k].touched_by_user = touched
        if key in self._rows:
            self._rows[key].set_value(val)
            self._rows[key].touched_by_user = True
        self.validate_ui()
        self.sync_access_state()
        self._update_buttons()

    def set_transaction_busy(self, busy: bool) -> None:
        self._tx_busy = busy
        self.sync_access_state()
        self._update_buttons()

    def _update_buttons(self) -> None:
        disabled = self._tx_busy or self._saving_in_progress
        self.btn_save.setEnabled(not disabled)
        self.btn_reload.setEnabled(not disabled)
        self.btn_add.setEnabled(not disabled)
        self.chk_show_all.setEnabled(not disabled)

    def _on_save_clicked(self) -> None:
        if self._saving_in_progress or self._tx_busy:
            return
        assert self._doc is not None
        self._saving_in_progress = True
        self._update_buttons()
        try:
            errors = self.validate_ui()
            if errors:
                QMessageBox.warning(
                    self,
                    APP_NAME,
                    "Please fix the highlighted validation errors before saving.",
                )
                return

            candidates, removed = self._candidate_values_and_removed()
            try:
                _norm, changes, _rendered = self.env_service.prepare_save(
                    self._doc, candidates, removed_keys=removed
                )
            except EnvValidationError as exc:
                for key, msg in exc.errors.items():
                    if key in self._rows:
                        self._rows[key].error_label.setText(msg)
                QMessageBox.warning(self, APP_NAME, str(exc))
                return
            except ExternalModificationError as exc:
                ans = QMessageBox.question(
                    self,
                    APP_NAME,
                    f"{exc}\n\nReload .env from disk now? (Unsaved edits will be lost.)",
                    SB.Yes | SB.No,
                    SB.No,
                )
                if ans == SB.Yes:
                    self.reload()
                return
            except AuthorizationError as exc:
                QMessageBox.warning(self, APP_NAME, str(exc))
                return

            if not changes:
                QMessageBox.information(self, APP_NAME, "No changes to save.")
                return

            worker_state = self.safe_restart.ctl.state
            restart_status = self.safe_restart.status()
            will_restart_worker = (
                worker_state != RunState.STOPPED
                or restart_status.phase in (RestartPhase.WAITING_MANUAL, RestartPhase.STOPPING, RestartPhase.TIMED_OUT)
            )
            waiting_manual = (
                worker_state == RunState.WAITING_MANUAL
                or restart_status.phase == RestartPhase.WAITING_MANUAL
            )
            will_restart_chrome = any(c.key in CHROME_RESTART_KEYS for c in changes)

            dlg = EnvPreviewDialog(
                changes=changes,
                will_restart_worker=will_restart_worker,
                waiting_manual=waiting_manual,
                will_restart_chrome=will_restart_chrome,
                parent=self,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return

            try:
                result = self.safe_restart.apply_env_change(
                    self._doc, candidates, removed_keys=removed
                )
            except Exception as exc:
                QMessageBox.warning(self, APP_NAME, str(exc))
                return

            if result.applied_immediately:
                self.reload()
                self.status_banner.setText("Saved .env with verified backup. Worker remains stopped.")
                self.status_banner.setObjectName("ok")
            else:
                self.status_banner.setText(
                    "Changes queued for Safe Restart. .env will be updated once the worker stops."
                )
                self.status_banner.setObjectName("muted")
            self.status_banner.style().unpolish(self.status_banner)
            self.status_banner.style().polish(self.status_banner)

            if self.on_after_apply:
                self.on_after_apply()
        finally:
            self._saving_in_progress = False
            self._update_buttons()
