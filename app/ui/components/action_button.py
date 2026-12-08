from __future__ import annotations

from PySide6.QtCore import QSize
from PySide6.QtWidgets import QPushButton

from ..theme.icons import get_icon


def ActionButton(
    text: str,
    variant: str = "secondary",
    icon_name: str | None = None,
    tooltip: str = "",
    parent=None,
) -> QPushButton:
    """Create a consistently styled QPushButton (primary, secondary, accent, danger, small, link)."""
    btn = QPushButton(text, parent)
    if variant == "primary":
        btn.setObjectName("primary")
    elif variant == "accent":
        btn.setObjectName("accent")
    elif variant == "danger":
        btn.setObjectName("danger")
    elif variant == "small":
        btn.setObjectName("small")
    elif variant == "link":
        btn.setObjectName("link_btn")

    if icon_name:
        color = "#FFFFFF" if variant in ("primary", "accent") else ("#DC2626" if variant == "danger" else "#475569")
        btn.setIcon(get_icon(icon_name, color, 15, pad_right=4))
        btn.setIconSize(QSize(19, 15))
    if tooltip:
        btn.setToolTip(tooltip)
    return btn
