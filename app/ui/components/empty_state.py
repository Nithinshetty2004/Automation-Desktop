from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel, QPushButton, QVBoxLayout

from ..theme.icons import get_icon
from ..theme.tokens import TEXT_MUTED


class EmptyState(QFrame):
    """Restrained empty-state container when tables or views have zero items."""

    def __init__(
        self,
        title: str,
        description: str = "",
        icon_name: str = "info",
        action_text: str = "",
        on_action=None,
        parent=None,
    ):
        super().__init__(parent, objectName="card")
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 28, 24, 28)
        root.setSpacing(8)
        root.setAlignment(Qt.AlignmentFlag.AlignCenter)

        icon_lbl = QLabel()
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setPixmap(get_icon(icon_name, TEXT_MUTED, 28).pixmap(28, 28))
        root.addWidget(icon_lbl)

        self.title_lbl = QLabel(title, objectName="card_title")
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.title_lbl)

        self.desc_lbl = QLabel(description, objectName="muted")
        self.desc_lbl.setWordWrap(True)
        self.desc_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if not description:
            self.desc_lbl.hide()
        root.addWidget(self.desc_lbl)

        self.action_btn = QPushButton(action_text)
        if action_text and on_action:
            self.action_btn.clicked.connect(on_action)
            root.addWidget(self.action_btn, 0, Qt.AlignmentFlag.AlignCenter)
        else:
            self.action_btn.hide()

    def set_message(self, title: str, description: str = "") -> None:
        self.title_lbl.setText(title)
        self.desc_lbl.setText(description)
        self.desc_lbl.setVisible(bool(description))
