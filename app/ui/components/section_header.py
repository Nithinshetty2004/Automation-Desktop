from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget


class SectionHeader(QWidget):
    """Consistent card or panel section header with optional right-aligned action widget."""

    def __init__(self, title: str, subtitle: str = "", parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        self.title_lbl = QLabel(title, objectName="section_title")
        text_col.addWidget(self.title_lbl)

        self.subtitle_lbl = QLabel(subtitle, objectName="muted")
        self.subtitle_lbl.setWordWrap(True)
        if not subtitle:
            self.subtitle_lbl.hide()
        text_col.addWidget(self.subtitle_lbl)

        root.addLayout(text_col, 1)
        self._actions_layout = QHBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 0, 0)
        self._actions_layout.setSpacing(8)
        root.addLayout(self._actions_layout)

    def add_action(self, widget: QWidget) -> None:
        self._actions_layout.addWidget(widget)
