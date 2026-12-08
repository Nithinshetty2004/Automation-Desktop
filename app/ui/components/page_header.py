from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget


class PageHeader(QWidget):
    """In-page toolbar / action strip keeping page actions consistent and uncrowded."""

    def __init__(self, title: str, description: str = "", parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 4)
        root.setSpacing(12)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self.title_lbl = QLabel(title, objectName="section_title")
        col.addWidget(self.title_lbl)

        self.desc_lbl = QLabel(description, objectName="muted")
        self.desc_lbl.setWordWrap(True)
        if not description:
            self.desc_lbl.hide()
        col.addWidget(self.desc_lbl)
        root.addLayout(col, 1)

        self._actions = QHBoxLayout()
        self._actions.setContentsMargins(0, 0, 0, 0)
        self._actions.setSpacing(8)
        root.addLayout(self._actions)

    def add_action(self, widget: QWidget) -> None:
        self._actions.addWidget(widget)
