from __future__ import annotations

from PySide6.QtWidgets import QMessageBox

SB = QMessageBox.StandardButton


def confirm_action(
    parent,
    title: str,
    summary: str,
    details: str = "",
    confirm_danger: bool = False,
) -> bool:
    """Display a clear commercial confirmation dialog explaining consequences."""
    body = summary if not details else f"{summary}\n\n{details}"
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Icon.Warning if confirm_danger else QMessageBox.Icon.Question)
    box.setText(body)
    box.setStandardButtons(SB.Yes | SB.No)
    box.setDefaultButton(SB.No)
    return box.exec() == SB.Yes
