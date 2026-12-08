from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..theme.tokens import ERROR, INFO, SUCCESS, TEXT_SECONDARY, WARNING


@dataclass(frozen=True)
class NotificationItem:
    title: str
    message: str
    level: str
    timestamp: str


class _ToastCard(QFrame):
    def __init__(self, title: str, message: str, level: str, on_close):
        super().__init__(objectName="toast_card")
        accent = {
            "success": SUCCESS,
            "warning": WARNING,
            "error": ERROR,
            "info": INFO,
        }.get(level, INFO)
        self.setStyleSheet(
            f"QFrame#toast_card {{ background: #FFFFFF; border: 1px solid #CBD5E1; "
            f"border-left: 4px solid {accent}; border-radius: 8px; }}"
        )
        root = QHBoxLayout(self)
        root.setContentsMargins(12, 10, 10, 10)
        root.setSpacing(10)

        col = QVBoxLayout()
        col.setSpacing(2)
        t_lbl = QLabel(title, objectName="card_title")
        m_lbl = QLabel(message, objectName="muted")
        m_lbl.setWordWrap(True)
        col.addWidget(t_lbl)
        if message:
            col.addWidget(m_lbl)
        root.addLayout(col, 1)

        btn_x = QPushButton("×", objectName="small")
        btn_x.setFixedSize(22, 22)
        btn_x.clicked.connect(lambda: on_close(self))
        root.addWidget(btn_x, 0, Qt.AlignmentFlag.AlignTop)


class ToastManager(QWidget):
    """Floating top-right toast stack inside the MainWindow without external overlays."""

    def __init__(self, parent: QWidget, on_history_changed=None):
        super().__init__(parent)
        self.enabled = True
        self._on_history_changed = on_history_changed
        self.history: list[NotificationItem] = []
        self._cards: list[_ToastCard] = []

        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setWindowFlags(Qt.WindowType.Widget)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)
        self.hide()

    def show_toast(self, title: str, message: str = "", level: str = "info", duration_ms: int = 4200) -> None:
        self.history.insert(
            0,
            NotificationItem(
                title=title,
                message=message,
                level=level,
                timestamp=time.strftime("%H:%M:%S"),
            ),
        )
        if len(self.history) > 50:
            self.history = self.history[:50]
        if self._on_history_changed:
            self._on_history_changed()

        if not self.enabled:
            return

        card = _ToastCard(title, message, level, self._dismiss)
        self._cards.append(card)
        self._layout.addWidget(card)
        while len(self._cards) > 4:
            self._dismiss(self._cards[0])
        self._reposition()
        self.show()
        self.raise_()
        if duration_ms > 0:
            QTimer.singleShot(duration_ms, lambda c=card: self._dismiss(c))

    def _dismiss(self, card: _ToastCard) -> None:
        if card not in self._cards:
            return
        self._cards.remove(card)
        self._layout.removeWidget(card)
        card.deleteLater()
        if not self._cards:
            self.hide()
        else:
            self._reposition()

    def reposition(self) -> None:
        self._reposition()

    def _reposition(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        w = min(360, max(240, p.width() // 3))
        self.setFixedWidth(w)
        self.adjustSize()
        x = max(12, p.width() - w - 18)
        y = 66
        self.move(x, y)
