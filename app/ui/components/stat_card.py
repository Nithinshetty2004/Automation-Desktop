from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout

from ..theme.icons import get_icon
from ..theme.tokens import TEXT_SECONDARY


class StatCard(QFrame):
    """Compact operational metric card with title, numerical value, subtle icon, and note."""

    def __init__(
        self,
        title: str,
        value: str = "0",
        hint: str = "",
        icon_name: str = "activity",
        accent_color: str = TEXT_SECONDARY,
        parent=None,
    ):
        super().__init__(parent, objectName="stat_card")
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.title_lbl = QLabel(title, objectName="stat_title")
        top.addWidget(self.title_lbl, 1)

        self.icon_lbl = QLabel()
        self.icon_lbl.setPixmap(get_icon(icon_name, accent_color, 16).pixmap(16, 16))
        self.icon_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        top.addWidget(self.icon_lbl)
        root.addLayout(top)

        self.value_lbl = QLabel(value, objectName="stat_value")
        self.value_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.value_lbl)

        self.hint_lbl = QLabel(hint, objectName="muted")
        self.hint_lbl.setWordWrap(True)
        if not hint:
            self.hint_lbl.hide()
        root.addWidget(self.hint_lbl)

    def set_value(self, value: str, hint: str | None = None, accent_color: str | None = None) -> None:
        self.value_lbl.setText(str(value))
        if accent_color:
            self.value_lbl.setStyleSheet(f"color: {accent_color};")
        if hint is not None:
            self.hint_lbl.setText(hint)
            self.hint_lbl.setVisible(bool(hint))
