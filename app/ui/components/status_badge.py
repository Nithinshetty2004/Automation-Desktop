from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from ..theme.tokens import (
    BG_SUBTLE,
    BORDER_SUBTLE,
    ERROR,
    ERROR_BG,
    ERROR_BORDER,
    INFO,
    INFO_BG,
    INFO_BORDER,
    SUCCESS,
    SUCCESS_BG,
    SUCCESS_BORDER,
    TEXT_SECONDARY,
    WARNING,
    WARNING_BG,
    WARNING_BORDER,
)

TONES: dict[str, tuple[str, str, str]] = {
    "neutral": (TEXT_SECONDARY, BG_SUBTLE, BORDER_SUBTLE),
    "success": (SUCCESS, SUCCESS_BG, SUCCESS_BORDER),
    "warning": (WARNING, WARNING_BG, WARNING_BORDER),
    "error": (ERROR, ERROR_BG, ERROR_BORDER),
    "info": (INFO, INFO_BG, INFO_BORDER),
}


class StatusBadge(QWidget):
    """Compact semantic status pill with dot indicator and label."""

    def __init__(self, text: str = "-", tone: str = "neutral", parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.pill = QLabel(text, objectName="status_pill")
        self.pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.pill)
        self.set_status(text, tone)

    def set_status(self, text: str, tone: str = "neutral") -> None:
        fg, bg, bd = TONES.get(tone, TONES["neutral"])
        self.pill.setText(f"●  {text}")
        self.pill.setStyleSheet(
            f"QLabel#status_pill {{ color: {fg}; background-color: {bg}; "
            f"border: 1px solid {bd}; border-radius: 6px; padding: 3px 10px; "
            f"font-size: 8.5pt; font-weight: 600; }}"
        )

    def text(self) -> str:
        return self.pill.text()
