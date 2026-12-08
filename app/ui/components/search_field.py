from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QWidget

from ..theme.icons import get_icon
from ..theme.tokens import TEXT_MUTED


class SearchField(QWidget):
    """Consistent search input with leading search icon and built-in clear button."""

    textChanged = Signal(str)

    def __init__(self, placeholder: str = "Search...", parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.setClearButtonEnabled(True)
        self.edit.addAction(
            get_icon("search", TEXT_MUTED, 15),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        self.edit.textChanged.connect(self.textChanged.emit)
        layout.addWidget(self.edit)

    def text(self) -> str:
        return self.edit.text()

    def setText(self, text: str) -> None:
        self.edit.setText(text)

    def clear(self) -> None:
        self.edit.clear()
