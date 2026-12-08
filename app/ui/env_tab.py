from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame, QGridLayout,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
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
    toggle_btn: QPushButton | None = None
    default_btn: QPushButton | None = None
    lock_badge: QLabel | None = None
    lock_btn: QPushButton | None = None
    touched_by_user: bool = False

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
        self._tx_busy = False
        self._saving_in_progress = False

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Header action bar
        top = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title_box.addWidget(QLabel("Environment Configuration (.env)", objectName="section_title"))
        self.subtitle = QLabel("", objectName="muted")
        title_box.addWidget(self.subtitle)
        top.addLayout(title_box, 1)

        self.btn_reload = QPushButton("Reload")
        self.btn_add = QPushButton("Add Variable...")
        self.btn_save = QPushButton("Save Changes", objectName="primary")
        self.chk_show_all = QCheckBox("Show all code defaults")
        top.addWidget(self.chk_show_all)
        top.addWidget(self.btn_reload)
        top.addWidget(self.btn_add)
        top.addWidget(self.btn_save)
        root.addLayout(top)

        self.status_banner = QLabel("", objectName="muted")
        self.status_banner.setWordWrap(True)
        root.addWidget(self.status_banner)

        # Scrollable form card
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.card = QFrame(objectName="card")
        self.form_layout = QGridLayout(self.card)
        self.form_layout.setContentsMargins(18, 16, 18, 16)
        self.form_layout.setHorizontalSpacing(14)
        self.form_layout.setVerticalSpacing(10)
        self.form_layout.setColumnStretch(0, 0)
        self.form_layout.setColumnStretch(1, 3)
        self.form_layout.setColumnStretch(2, 0)
        self.scroll.setWidget(self.card)
        root.addWidget(self.scroll, 1)

        self.chk_show_all.toggled.connect(self._on_toggle_show_all)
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
        return keys

    def reload(self) -> None:
        self._extra_keys = []
        self._doc = self.env_service.load()
        self._schema = self.env_service.schema()
        self._rebuild_form()
        self.subtitle.setText(f"Editing: {self._doc.path}")
        self.status_banner.setText("")
        self.validate_ui()
        self.sync_access_state()
        self._update_buttons()

    def has_unsaved_edits(self) -> bool:
        if self._doc is None:
            return False
        for key, row in self._rows.items():
            if row.in_env_originally:
                if row.current_value() != row.initial_value:
                    return True
            else:
                if row.touched_by_user and row.current_value() != row.initial_value:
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
        assert self._doc is not None
        keys = self._display_keys(self._doc, self._schema)

        for row_idx, key in enumerate(keys):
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
            if spec and spec.description:
                key_lbl.setToolTip(spec.description)
            if not in_env:
                key_lbl.setText(f"{key} (default)")
                key_lbl.setObjectName("key")

            secret = is_secret_key(key, spec)
            is_sys = (key == "SYSTEM_ID")

            widget, toggle_btn, lock_badge, lock_btn = self._build_control(key, spec, initial, secret, is_sys)
            default_btn = None
            if not is_sys and spec is not None and (spec.default != "" or spec.field_type == FieldType.ENUM):
                default_val_label = spec.default if spec.default != "" else "(empty)"
                default_btn = QPushButton("Default", objectName="small")
                default_btn.setToolTip(f"Reset to code default: {default_val_label}")

            err_lbl = QLabel("", objectName="error")
            err_lbl.setWordWrap(True)
            err_lbl.hide()

            self.form_layout.addWidget(key_lbl, row_idx, 0, Qt.AlignmentFlag.AlignVCenter)

            ctrl_wrap = QWidget()
            ctrl_box = QHBoxLayout(ctrl_wrap)
            ctrl_box.setContentsMargins(0, 0, 0, 0)
            ctrl_box.setSpacing(6)
            ctrl_box.addWidget(widget, 1)
            if toggle_btn is not None:
                ctrl_box.addWidget(toggle_btn)
            if default_btn is not None:
                ctrl_box.addWidget(default_btn)
            if lock_badge is not None:
                ctrl_box.addWidget(lock_badge)
            if lock_btn is not None:
                ctrl_box.addWidget(lock_btn)

            self.form_layout.addWidget(ctrl_wrap, row_idx, 1)
            self.form_layout.addWidget(err_lbl, row_idx, 2)

            field_row = FieldRow(
                key=key,
                spec=spec,
                widget=widget,
                error_label=err_lbl,
                in_env_originally=in_env,
                initial_value=initial,
                is_secret=secret,
                is_system_id=is_sys,
                toggle_btn=toggle_btn,
                default_btn=default_btn,
                lock_badge=lock_badge,
                lock_btn=lock_btn,
                touched_by_user=(key in self._extra_keys),
            )
            if default_btn is not None:
                default_btn.clicked.connect(lambda _=False, r=field_row: self._reset_row_to_default(r))
            self._rows[key] = field_row
            self._wire_change_signals(field_row)

        self.form_layout.setRowStretch(len(keys), 1)
        self.form_layout.setColumnStretch(1, 3)
        self.form_layout.setColumnStretch(2, 0)

    def _build_control(
        self,
        key: str,
        spec: FieldSpec | None,
        initial: str,
        secret: bool,
        is_sys: bool,
    ):
        toggle_btn = None
        lock_badge = None
        lock_btn = None
        ft = spec.field_type if spec else FieldType.STR

        if ft == FieldType.BOOL:
            cb = QCheckBox()
            if key == "CONTINUE_AFTER_DEED":
                cb.setText("Continue normal worklist after specific deed is submitted")
            cb.setChecked(initial.strip().lower() in ("1", "true", "yes"))
            return cb, None, None, None

        if ft == FieldType.ENUM and spec is not None:
            combo = QComboBox()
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
            return combo, None, None, None

        edit = QLineEdit()
        edit.setText(initial)
        if spec and spec.description:
            edit.setPlaceholderText(spec.description)

        if secret:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            toggle_btn = QPushButton("Show", objectName="small")
            toggle_btn.setCheckable(True)
            toggle_btn.toggled.connect(
                lambda checked, e=edit, b=toggle_btn: self._toggle_secret(e, b, checked)
            )

        if is_sys:
            edit.setReadOnly(True)
            lock_badge = QLabel("Locked", objectName="badge_locked")
            lock_btn = QPushButton("Unlock...", objectName="small")
            lock_btn.clicked.connect(self._on_system_lock_clicked)

        return edit, toggle_btn, lock_badge, lock_btn

    @staticmethod
    def _toggle_secret(edit: QLineEdit, btn: QPushButton, checked: bool) -> None:
        edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        btn.setText("Hide" if checked else "Show")

    def _wire_change_signals(self, row: FieldRow) -> None:
        def _on_edited(*_):
            row.touched_by_user = True
            if row.is_system_id and self.access_session.has(Level.ADMIN):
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
        if not row.in_env_originally and not row.touched_by_user:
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
        if row is None or not isinstance(row.widget, QLineEdit):
            return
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
