from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ..theme.icons import get_icon
from ..theme.tokens import TEXT_SECONDARY
from .status_badge import StatusBadge


class TopBar(QFrame):
    """Compact header bar displaying page title, breadcrumb/description, worker & access status, notifications, and About."""

    notifications_clicked = Signal()
    about_clicked = Signal()
    security_clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, objectName="topbar")
        self.setFixedHeight(60)

        root = QHBoxLayout(self)
        root.setContentsMargins(20, 8, 20, 8)
        root.setSpacing(8)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(1)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self.breadcrumb_lbl = QLabel("Automation /", objectName="muted")
        self.title_lbl = QLabel("Overview", objectName="topbar_title")
        title_row.addWidget(self.breadcrumb_lbl)
        title_row.addWidget(self.title_lbl)
        title_row.addStretch(1)
        left.addLayout(title_row)

        self.desc_lbl = QLabel("", objectName="topbar_desc")
        left.addWidget(self.desc_lbl)
        root.addLayout(left, 1)

        self.worker_badge = StatusBadge("Stopped", "neutral")
        self.worker_badge.pill.setFixedHeight(28)
        root.addWidget(self.worker_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self.sys_chip = QLabel("SYSTEM: Unset", objectName="badge_locked")
        self.sys_chip.setFixedHeight(28)
        self.sys_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.sys_chip, 0, Qt.AlignmentFlag.AlignVCenter)

        self.lock_btn = QPushButton("Locked", objectName="small")
        self.lock_btn.setFixedHeight(28)
        self.lock_btn.setIcon(get_icon("lock", TEXT_SECONDARY, 14, pad_right=4))
        self.lock_btn.setIconSize(QSize(18, 14))
        self.lock_btn.setToolTip("Open Access & Security status")
        self.lock_btn.clicked.connect(self.security_clicked.emit)
        root.addWidget(self.lock_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.notif_btn = QPushButton("0", objectName="small")
        self.notif_btn.setFixedHeight(28)
        self.notif_btn.setIcon(get_icon("bell", TEXT_SECONDARY, 14, pad_right=4))
        self.notif_btn.setIconSize(QSize(18, 14))
        self.notif_btn.setToolTip("Open notifications; the number shows unread items")
        self.notif_btn.clicked.connect(self.notifications_clicked.emit)
        root.addWidget(self.notif_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.btn_about = QPushButton("About", objectName="small")
        self.btn_about.setFixedHeight(28)
        self.btn_about.setToolTip("Installed version and runtime directories")
        self.btn_about.clicked.connect(self.about_clicked.emit)
        root.addWidget(self.btn_about, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_page(self, title: str, description: str = "") -> None:
        self.title_lbl.setText(title)
        self.desc_lbl.setText(description)
        self.desc_lbl.setVisible(bool(description))

    def set_status(
        self,
        worker_text: str,
        worker_tone: str,
        system_id: str,
        lock_label: str,
        is_unlocked: bool,
        notification_count: int = 0,
    ) -> None:
        self.worker_badge.set_status(worker_text, worker_tone)
        self.sys_chip.setText(f"System {system_id}" if system_id else "SYSTEM_ID unset")
        self.lock_btn.setText(lock_label)
        self.lock_btn.setIcon(get_icon("unlock" if is_unlocked else "lock", TEXT_SECONDARY, 14, pad_right=4))
        self.lock_btn.setIconSize(QSize(18, 14))
        self.notif_btn.setText(str(notification_count))
