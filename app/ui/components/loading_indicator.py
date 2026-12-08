from __future__ import annotations

from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar


class LoadingIndicator(QFrame):
    """Lightweight inline loading bar for asynchronous operations."""

    def __init__(self, text: str = "Loading...", parent=None):
        super().__init__(parent, objectName="banner_info")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)

        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setFixedWidth(96)
        self.bar.setFixedHeight(10)
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)

        self.label = QLabel(text, objectName="muted")
        self.label.setWordWrap(True)
        layout.addWidget(self.label, 1)
        self.hide()

    def start(self, text: str = "Loading...") -> None:
        self.label.setText(text)
        self.show()

    def stop(self) -> None:
        self.hide()
