from __future__ import annotations

import time
from dataclasses import dataclass, replace

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from ..theme.tokens import ERROR, INFO, SUCCESS, WARNING


@dataclass(frozen=True)
class NotificationItem:
    notification_id: int
    title: str
    message: str
    level: str
    timestamp: str
    is_read: bool = False


class _NotificationCard(QFrame):
    def __init__(self, item: NotificationItem, on_mark_read):
        super().__init__(objectName="notification_card")
        self.item = item
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(12)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(3)
        self.title_label = QLabel(item.title, objectName="card_title")
        self.message_label = QLabel(item.message, objectName="muted")
        self.message_label.setWordWrap(True)
        self.status_label = QLabel("Read" if item.is_read else "Unread", objectName="notification_read_status")
        text_layout.addWidget(self.title_label)
        if item.message:
            text_layout.addWidget(self.message_label)
        text_layout.addWidget(QLabel(item.timestamp, objectName="muted"))
        layout.addLayout(text_layout, 1)

        action_layout = QVBoxLayout()
        action_layout.addWidget(self.status_label)
        self.mark_read_button = QPushButton("Mark as read", objectName="small")
        self.mark_read_button.setObjectName("mark_read_button")
        self.mark_read_button.setEnabled(not item.is_read)
        self.mark_read_button.clicked.connect(self._mark_read)
        self._on_mark_read = on_mark_read
        action_layout.addWidget(self.mark_read_button)
        layout.addLayout(action_layout)

    def _mark_read(self) -> None:
        if self.item.is_read or not self._on_mark_read(self.item.notification_id):
            return
        self.item = replace(self.item, is_read=True)
        self.status_label.setText("Read")
        self.mark_read_button.setEnabled(False)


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

        btn_x = QPushButton("×", objectName="toast_close")
        btn_x.setFixedSize(26, 26)
        btn_x.setToolTip("Dismiss notification")
        btn_x.setAccessibleName("Dismiss notification")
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
        self._next_notification_id = 1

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
                notification_id=self._next_notification_id,
                title=title,
                message=message,
                level=level,
                timestamp=time.strftime("%H:%M:%S"),
            ),
        )
        self._next_notification_id += 1
        if len(self.history) > 50:
            self.history = self.history[:50]
        self._notify_history_changed()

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

    @property
    def unread_count(self) -> int:
        return sum(not item.is_read for item in self.history)

    def mark_as_read(self, notification_id: int) -> bool:
        for index, item in enumerate(self.history):
            if item.notification_id != notification_id:
                continue
            if item.is_read:
                return False
            self.history[index] = replace(item, is_read=True)
            self._notify_history_changed()
            return True
        return False

    def _notify_history_changed(self) -> None:
        if self._on_history_changed:
            self._on_history_changed()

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


class NotificationCenterDialog(QDialog):
    def __init__(self, history: list[NotificationItem], on_mark_read, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Recent Notifications")
        self.resize(560, 480)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        root.addWidget(QLabel("Notifications", objectName="section_title"))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        self.cards_layout = QVBoxLayout(content)
        self.cards_layout.setContentsMargins(2, 2, 2, 2)
        self.cards_layout.setSpacing(8)
        if history:
            for item in history:
                self.cards_layout.addWidget(_NotificationCard(item, on_mark_read))
        else:
            self.cards_layout.addWidget(QLabel("There are no recent notifications.", objectName="muted"))
        self.cards_layout.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)
