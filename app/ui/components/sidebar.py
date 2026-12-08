from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from ..theme.icons import get_icon
from ..theme.tokens import ACCENT_PRIMARY, TEXT_SECONDARY


@dataclass(frozen=True)
class NavItem:
    key: str
    label: str
    icon: str
    description: str


NAV_ITEMS: list[NavItem] = [
    NavItem("overview", "Overview", "overview", "Operational status, metrics, and recent system activity"),
    NavItem("automation", "Automation", "automation", "Execution controls, mode settings, and run history"),
    NavItem("deeds", "Deeds", "deeds", "Deed processing records, statuses, filters, and logs"),
    NavItem("downloads", "Downloads", "downloads", "Downloaded deed files with protected Recycle Bin deletion"),
    NavItem("terminal", "Terminal", "terminal", "Live worker stdout/stderr console and stream controls"),
    NavItem("logs", "Logs", "logs", "Searchable centralized JSONL log explorer and export"),
    NavItem("files", "Files", "files", "Worklist, Thana lookup workbooks, and backup restoration"),
    NavItem("explorer", "Explorer", "files", "Master-key-gated browsing and management of application folders"),
    NavItem("env", "Environment", "env", "Structured .env configuration editor with key protection"),
    NavItem("updates", "Updates", "updates", "GitHub release check, verified download, and safe upgrade"),
    NavItem("security", "Access & Security", "security", "Session lock levels, expiration timer, and controls"),
    NavItem("settings", "Settings", "settings", "Desktop visual preferences, defaults, and app info"),
]


class Sidebar(QFrame):
    """Fixed or collapsible left navigation rail with top brand header and bottom telemetry."""

    page_selected = Signal(str)
    collapsed_changed = Signal(bool)

    EXPANDED_WIDTH = 238
    COLLAPSED_WIDTH = 68

    def __init__(self, app_name: str, version: str, icon_path: str = "", collapsed: bool = False, parent=None):
        super().__init__(parent, objectName="sidebar")
        self._app_name = app_name
        self._version = version
        self._collapsed = bool(collapsed)
        self._active_key = "overview"
        self._accent = ACCENT_PRIMARY
        self.buttons: dict[str, QPushButton] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 12, 10, 12)
        root.setSpacing(10)

        # Brand Header
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(4, 2, 2, 4)
        brand_row.setSpacing(10)

        self.logo_lbl = QLabel()
        self.logo_lbl.setFixedSize(28, 28)
        if icon_path:
            self.logo_lbl.setPixmap(QIcon(icon_path).pixmap(28, 28))
        brand_row.addWidget(self.logo_lbl)

        self._brand_text = QWidget()
        bt_l = QVBoxLayout(self._brand_text)
        bt_l.setContentsMargins(0, 0, 0, 0)
        bt_l.setSpacing(0)
        self.brand_lbl = QLabel(app_name, objectName="sidebar_brand")
        self.ver_top_lbl = QLabel(f"v{version}", objectName="sidebar_version")
        bt_l.addWidget(self.brand_lbl)
        bt_l.addWidget(self.ver_top_lbl)
        brand_row.addWidget(self._brand_text, 1)

        self.btn_toggle = QPushButton(objectName="sidebar_toggle")
        self.btn_toggle.setFixedSize(26, 26)
        self.btn_toggle.setToolTip("Collapse sidebar")
        self.btn_toggle.clicked.connect(self.toggle_collapsed)
        brand_row.addWidget(self.btn_toggle)
        root.addLayout(brand_row)

        # Navigation items inside subtle scroll area (helpful on short 768px height screens)
        nav_scroll = QScrollArea()
        nav_scroll.setWidgetResizable(True)
        nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        nav_scroll.setFrameShape(QFrame.Shape.NoFrame)

        nav_host = QWidget()
        nav_host.setStyleSheet("background: transparent;")
        nav_l = QVBoxLayout(nav_host)
        nav_l.setContentsMargins(0, 2, 0, 2)
        nav_l.setSpacing(2)

        for item in NAV_ITEMS:
            btn = QPushButton(item.label.replace("&", "&&"), objectName="nav_item")
            btn.setCheckable(False)
            btn.setIconSize(QSize(17, 17))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"{item.label} — {item.description}")
            btn.setProperty("nav_key", item.key)
            btn.setProperty("nav_label", item.label)
            btn.setProperty("nav_icon", item.icon)
            btn.setProperty("active", False)
            btn.clicked.connect(lambda _checked=False, k=item.key: self.page_selected.emit(k))
            nav_l.addWidget(btn)
            self.buttons[item.key] = btn

        nav_l.addStretch(1)
        nav_scroll.setWidget(nav_host)
        root.addWidget(nav_scroll, 1)

        # Bottom Status Card
        self.footer = QFrame(objectName="sidebar_footer")
        ft_l = QVBoxLayout(self.footer)
        ft_l.setContentsMargins(10, 9, 10, 9)
        ft_l.setSpacing(3)

        self.lbl_sys = QLabel("System: -", objectName="value")
        self.lbl_sys.setStyleSheet("font-size: 8.5pt;")
        self.lbl_worker = QLabel("Worker: Stopped", objectName="muted")
        self.lbl_worker.setStyleSheet("font-size: 8.5pt;")
        self.lbl_lock = QLabel("Access: Locked", objectName="muted")
        self.lbl_lock.setStyleSheet("font-size: 8.5pt;")
        self.lbl_ver = QLabel(f"Version v{version}", objectName="muted")
        self.lbl_ver.setStyleSheet("font-size: 8pt;")

        for lbl in (self.lbl_sys, self.lbl_worker, self.lbl_lock, self.lbl_ver):
            lbl.setWordWrap(False)
            ft_l.addWidget(lbl)
        root.addWidget(self.footer)

        self.set_collapsed(self._collapsed, emit=False)
        self.set_active(self._active_key)

    @property
    def is_collapsed(self) -> bool:
        return self._collapsed

    def set_accent(self, accent_color: str) -> None:
        self._accent = accent_color
        self._refresh_icons()

    def set_collapsed(self, collapsed: bool, emit: bool = True) -> None:
        self._collapsed = bool(collapsed)
        self.setFixedWidth(self.COLLAPSED_WIDTH if self._collapsed else self.EXPANDED_WIDTH)
        self._brand_text.setVisible(not self._collapsed)
        self.footer.setVisible(not self._collapsed)
        self.logo_lbl.setVisible(True)

        for key, btn in self.buttons.items():
            label = str(btn.property("nav_label") or "").replace("&", "&&")
            btn.setText("" if self._collapsed else f"  {label}")
            btn.setStyleSheet("text-align: center; padding: 7px;" if self._collapsed else "")

        self.btn_toggle.setIcon(
            get_icon("chevron-right" if self._collapsed else "chevron-left", TEXT_SECONDARY, 15)
        )
        self.btn_toggle.setToolTip("Expand sidebar" if self._collapsed else "Collapse sidebar")
        if emit:
            self.collapsed_changed.emit(self._collapsed)

    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed, emit=True)

    def set_active(self, key: str) -> None:
        self._active_key = key
        for k, btn in self.buttons.items():
            active = k == key
            btn.setProperty("active", active)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        for k, btn in self.buttons.items():
            active = k == self._active_key
            icon_name = str(btn.property("nav_icon") or "overview")
            btn.setIcon(get_icon(icon_name, self._accent if active else TEXT_SECONDARY, 16))

    def update_footer(self, system_id: str, worker_label: str, lock_label: str, version: str) -> None:
        self.lbl_sys.setText(f"System: {system_id or 'Unset'}")
        self.lbl_worker.setText(f"Worker: {worker_label}")
        self.lbl_lock.setText(f"Access: {lock_label}")
        self.lbl_ver.setText(f"Version v{version}")
        self.ver_top_lbl.setText(f"v{version}")
