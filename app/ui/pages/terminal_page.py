from __future__ import annotations

import time
from collections import deque
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QMessageBox, QPlainTextEdit, QVBoxLayout, QWidget,
)

from ...core.paths import APP_NAME
from ..components import ActionButton, SearchField


class _SubtabsCompatAdapter:
    """Backward-compatible adapter preserving D3 test contracts for subtabs inspection."""

    def __init__(self, on_open_logs=None):
        self._labels = ["Live Output", "Centralized Logs && Export"]
        self._on_open_logs = on_open_logs

    def count(self) -> int:
        return len(self._labels)

    def tabText(self, idx: int) -> str:
        return self._labels[idx] if 0 <= idx < len(self._labels) else ""

    def setCurrentIndex(self, idx: int) -> None:
        if idx == 1 and self._on_open_logs:
            self._on_open_logs()


class TerminalPage(QWidget):
    """Integrated live worker execution console with search, filter, pause/resume, and export."""

    MAX_BUFFER_LINES = 5000

    def __init__(
        self,
        ctl,
        log_service=None,
        shared_log_viewer=None,
        on_open_logs=None,
        follow_default: bool = True,
        font_size: int = 10,
    ):
        super().__init__()
        self.ctl = ctl
        self.log_viewer = shared_log_viewer
        self.on_open_logs = on_open_logs
        self.subtabs = _SubtabsCompatAdapter(on_open_logs=on_open_logs)

        self._raw_lines: deque[str] = deque(maxlen=self.MAX_BUFFER_LINES)
        self._paused = False
        self._paused_buffer: list[str] = []
        self._pending_line = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 18)
        root.setSpacing(12)

        # Toolbar card
        bar_card = QFrame(objectName="card")
        bar_l = QHBoxLayout(bar_card)
        bar_l.setContentsMargins(14, 10, 14, 10)
        bar_l.setSpacing(8)

        self.search_input = SearchField("Search terminal output...")
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(["All Output", "Errors & Warnings", "Search Matches Only"])
        self.follow = QCheckBox("Follow latest")
        self.follow.setChecked(bool(follow_default))
        self.btn_pause = ActionButton("Pause", "secondary", parent=self)
        self.btn_pause.setCheckable(True)
        self.btn_export = ActionButton("Export Visible...", "secondary", parent=self)
        self.btn_clear = ActionButton("Clear View", "secondary", parent=self)
        self.btn_logs = ActionButton("Centralized Logs ->", "link", "logs", parent=self)
        if on_open_logs:
            self.btn_logs.clicked.connect(on_open_logs)

        bar_l.addWidget(self.search_input, 2)
        bar_l.addWidget(QLabel("Filter:", objectName="key"))
        bar_l.addWidget(self.filter_combo)
        bar_l.addWidget(self.follow)
        bar_l.addWidget(self.btn_pause)
        bar_l.addWidget(self.btn_export)
        bar_l.addWidget(self.btn_clear)
        if on_open_logs:
            bar_l.addWidget(self.btn_logs)
        root.addWidget(bar_card)

        self.lbl_meta = QLabel(f"Buffer: 0 / {self.MAX_BUFFER_LINES} lines (clearing view never deletes log files)", objectName="muted")
        root.addWidget(self.lbl_meta)

        self.view = QPlainTextEdit(objectName="terminal_view")
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(self.MAX_BUFFER_LINES)
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.set_terminal_font_size(font_size)
        root.addWidget(self.view, 1)

        self.search_input.textChanged.connect(self._rerender)
        self.filter_combo.currentIndexChanged.connect(self._rerender)
        self.btn_pause.toggled.connect(self._on_pause_toggled)
        self.btn_clear.clicked.connect(self.clear_view)
        self.btn_export.clicked.connect(self._export_visible)

    def set_terminal_font_size(self, size: int) -> None:
        sz = max(8, min(16, int(size)))
        self.view.setFont(QFont("Consolas", sz))

    def set_follow_default(self, enabled: bool) -> None:
        self.follow.setChecked(bool(enabled))

    def _on_pause_toggled(self, paused: bool) -> None:
        self._paused = paused
        self.btn_pause.setText("Resume" if paused else "Pause")
        if not paused and self._paused_buffer:
            queued = "".join(self._paused_buffer)
            self._paused_buffer.clear()
            self.append(queued)

    def clear_view(self) -> None:
        self._raw_lines.clear()
        self._pending_line = ""
        self._paused_buffer.clear()
        self.view.clear()
        self._update_meta()

    def _line_matches(self, line: str) -> bool:
        mode = self.filter_combo.currentText()
        term = self.search_input.text().strip().lower()
        low = line.lower()
        if mode == "Errors & Warnings":
            if not any(tok in low for tok in ("error", "warn", "traceback", "exception", "failed", "critical")):
                return False
        elif mode == "Search Matches Only" and term:
            if term not in low:
                return False
        if mode != "Search Matches Only" and term and self.filter_combo.currentIndex() == 2:
            return term in low
        return True

    def append(self, text: str) -> None:
        if not text:
            return
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if self._paused:
            self._paused_buffer.append(text)
            self._update_meta()
            return

        combined = self._pending_line + text
        parts = combined.split("\n")
        self._pending_line = parts.pop()
        for line in parts:
            self._raw_lines.append(line)

        filtering_active = self.filter_combo.currentIndex() != 0
        if not filtering_active:
            bar = self.view.verticalScrollBar()
            keep = bar.value()
            self.view.moveCursor(QTextCursor.MoveOperation.End)
            self.view.insertPlainText(text)
            bar.setValue(bar.maximum() if self.follow.isChecked() else keep)
        else:
            self._rerender()
        self._update_meta()

    def _rerender(self) -> None:
        mode = self.filter_combo.currentText()
        term = self.search_input.text().strip().lower()
        lines = list(self._raw_lines)
        if self._pending_line:
            lines.append(self._pending_line)

        if mode == "Errors & Warnings":
            shown = [
                ln for ln in lines
                if any(tok in ln.lower() for tok in ("error", "warn", "traceback", "exception", "failed", "critical"))
            ]
        elif term:
            shown = [ln for ln in lines if term in ln.lower()] if mode == "Search Matches Only" else lines
        else:
            shown = lines

        bar = self.view.verticalScrollBar()
        keep = bar.value()
        self.view.setPlainText("\n".join(shown) + ("\n" if shown else ""))
        bar.setValue(bar.maximum() if self.follow.isChecked() else keep)
        self._update_meta(len(shown))

    def _update_meta(self, shown_count: int | None = None) -> None:
        total = len(self._raw_lines)
        paused_note = f"  |  Paused ({len(self._paused_buffer)} queued)" if self._paused else ""
        shown_note = f"  |  Showing {shown_count} filtered line(s)" if shown_count is not None and shown_count != total else ""
        self.lbl_meta.setText(
            f"Buffer: {total} / {self.MAX_BUFFER_LINES} lines{shown_note}{paused_note} "
            "(Clearing display never deletes log files)"
        )

    def _export_visible(self) -> None:
        content = self.view.toPlainText()
        suggested = f"terminal_output_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        chosen, _ = QFileDialog.getSaveFileName(self, "Export Visible Terminal Output", suggested, "Text Files (*.txt);;All Files (*)")
        if not chosen:
            return
        try:
            Path(chosen).write_text(content, encoding="utf-8")
            QMessageBox.information(self, APP_NAME, f"Exported visible terminal output to:\n{chosen}")
        except OSError as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not save terminal output: {exc}")

    def shutdown(self) -> None:
        return
