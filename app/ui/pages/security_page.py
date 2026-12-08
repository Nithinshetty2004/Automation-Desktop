from __future__ import annotations

from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QVBoxLayout, QWidget,
)

from ...core.access import AccessSession, Level
from ...core.paths import APP_NAME
from ..components import ActionButton, PageHeader, StatusBadge


class SecurityPage(QWidget):
    """Shows and manages the current Admin, System, and Master access session."""

    def __init__(self, access_session: AccessSession, get_system_id, on_toast=None):
        super().__init__()
        self.access_session = access_session
        self.get_system_id = get_system_id
        self.on_toast = on_toast

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 20)
        root.setSpacing(14)
        root.addWidget(PageHeader(
            "Access & Security",
            "Manage access sessions. Credentials and stored hashes are never displayed.",
        ))

        session_card = QFrame(objectName="card")
        card_layout = QVBoxLayout(session_card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(12)

        head = QHBoxLayout()
        head.addWidget(QLabel("Current Session", objectName="section_title"), 1)
        self.status_badge = StatusBadge("Locked", "neutral")
        head.addWidget(self.status_badge)
        card_layout.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(8)
        self.fields: dict[str, QLabel] = {}
        for row, (key, title) in enumerate((
            ("levels", "Access levels"),
            ("system", "SYSTEM_ID"),
            ("expiration", "Session expiration"),
        )):
            grid.addWidget(QLabel(title, objectName="key"), row, 0)
            value = QLabel("-", objectName="value")
            value.setWordWrap(True)
            grid.addWidget(value, row, 1)
            self.fields[key] = value
        grid.setColumnStretch(1, 1)
        card_layout.addLayout(grid)

        actions = QHBoxLayout()
        self.btn_admin = ActionButton("Unlock Admin...", "secondary", "security", parent=self)
        self.btn_system = ActionButton("Unlock System...", "secondary", "lock", parent=self)
        self.btn_master = ActionButton("Unlock Master...", "primary", "unlock", parent=self)
        self.btn_lock = ActionButton("Lock Session", "danger", "lock", parent=self)
        for button in (self.btn_admin, self.btn_system, self.btn_master, self.btn_lock):
            actions.addWidget(button)
        actions.addStretch(1)
        card_layout.addLayout(actions)
        root.addWidget(session_card)

        info_card = QFrame(objectName="card")
        info_layout = QVBoxLayout(info_card)
        info_layout.setContentsMargins(18, 16, 18, 16)
        info_layout.setSpacing(8)
        info_layout.addWidget(QLabel("Available Access Levels", objectName="section_title"))
        for text in (
            "Admin: may modify SYSTEM_ID and other Admin-protected settings.",
            "System: authorizes protected Downloads deletion for the configured SYSTEM_ID.",
            "Master: grants Admin and System access, including deletion in all Downloads subfolders.",
            "All sessions expire after five minutes of inactivity. Locking ends every access level.",
        ):
            label = QLabel(text, objectName="muted")
            label.setWordWrap(True)
            info_layout.addWidget(label)
        root.addWidget(info_card)
        root.addStretch(1)

        self.btn_admin.clicked.connect(lambda: self._unlock(Level.ADMIN))
        self.btn_system.clicked.connect(lambda: self._unlock(Level.SYSTEM))
        self.btn_master.clicked.connect(lambda: self._unlock(Level.MASTER))
        self.btn_lock.clicked.connect(self._lock)
        self.refresh()

    def _unlock(self, level: Level) -> None:
        system_id = str(self.get_system_id() or "").strip()
        if level == Level.SYSTEM and not system_id:
            QMessageBox.warning(
                self,
                APP_NAME,
                "SYSTEM_ID is not configured. Configure it before using a System Access Key, "
                "or unlock with the Master Access Key.",
            )
            return

        labels = {
            Level.ADMIN: ("Admin Access", "Enter Admin Access Code or Master Access Key:"),
            Level.SYSTEM: (
                "System Access",
                f"Enter System Access Key for {system_id} or Master Access Key:",
            ),
            Level.MASTER: ("Master Access", "Enter Master Access Key:"),
        }
        title, prompt = labels[level]
        code, accepted = QInputDialog.getText(
            self,
            f"{APP_NAME} - {title}",
            prompt,
            QLineEdit.EchoMode.Password,
        )
        if not accepted:
            return
        if not self.access_session.unlock(
            level,
            code,
            system_id=system_id or None,
        ):
            QMessageBox.warning(self, APP_NAME, f"Invalid credential for {title.lower()}.")
            self.refresh()
            return

        info = self.access_session.session_info()
        is_master = info["has_master"]
        self.refresh()
        if self.on_toast:
            detail = "Master access is active for all protected actions." if is_master else f"{title} unlocked."
            self.on_toast("Access Unlocked", detail, "success")

    def _lock(self) -> None:
        if not self.access_session.session_info()["active"]:
            return
        self.access_session.lock()
        self.refresh()
        if self.on_toast:
            self.on_toast("Access Locked", "All access levels were locked.", "info")

    def refresh(self) -> None:
        info = self.access_session.session_info()
        active = bool(info["active"])
        master = bool(info["has_master"])
        if not active:
            self.status_badge.set_status("Locked", "neutral")
            self.fields["levels"].setText("None")
            self.fields["expiration"].setText("No active session")
        else:
            self.status_badge.set_status("Master Access" if master else "Unlocked", "success")
            if master:
                level_text = "Master - Admin + System (all Downloads folders)"
            else:
                labels = []
                if info["has_admin"]:
                    labels.append("Admin")
                if info["has_system"]:
                    labels.append("System")
                level_text = " + ".join(labels)
            self.fields["levels"].setText(level_text)
            remaining = int(info["remaining_seconds"])
            self.fields["expiration"].setText(
                f"Locks in {remaining // 60}:{remaining % 60:02d} after inactivity"
            )
        self.fields["system"].setText(str(self.get_system_id() or "(not configured)"))
        self.btn_system.setEnabled(bool(str(self.get_system_id() or "").strip()))
        self.btn_lock.setEnabled(active)
