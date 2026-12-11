from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication, QWidget

from ...core.paths import app_root, resource_path
from .tokens import ACCENT_PRIMARY, ACCENT_SOFT_MAP, THEME_PRESETS


def _locate_qss() -> Path:
    here = Path(__file__).resolve().with_name("light.qss")
    if here.is_file():
        return here
    bundled = app_root() / "app" / "ui" / "theme" / "light.qss"
    if bundled.is_file():
        return bundled
    return here


_QSS_PATH = _locate_qss()

_FALLBACK_QSS = ""
if _QSS_PATH.is_file():
    _FALLBACK_QSS = _QSS_PATH.read_text(encoding="utf-8")


def render_stylesheet(accent_color: str = ACCENT_PRIMARY, ui_theme: str = "default") -> str:
    accent = accent_color if accent_color in ACCENT_SOFT_MAP else ACCENT_PRIMARY
    hover, soft = ACCENT_SOFT_MAP.get(accent, ("#1D4ED8", "#EFF6FF"))
    palette = THEME_PRESETS.get(ui_theme, THEME_PRESETS["default"])
    qss_file = _locate_qss()
    raw = qss_file.read_text(encoding="utf-8") if qss_file.is_file() else _FALLBACK_QSS
    icons_dir = resource_path("icons").resolve().as_posix()
    rendered = (
        raw.replace("{{ACCENT}}", accent)
        .replace("{{ACCENT_HOVER}}", hover)
        .replace("{{ACCENT_SOFT}}", soft)
        .replace("{{ICONS_DIR}}", icons_dir)
    )
    for token_name, token_val in palette.items():
        rendered = rendered.replace(f"{{{{{token_name}}}}}", token_val)
    return rendered


class ThemeManager:
    """Applies the commercial Light Theme or an optional Modern Glass preset with user accent."""

    def __init__(self, accent_color: str = ACCENT_PRIMARY, ui_theme: str = "default"):
        self.accent_color = accent_color if accent_color in ACCENT_SOFT_MAP else ACCENT_PRIMARY
        self.ui_theme = ui_theme if ui_theme in THEME_PRESETS else "default"

    @property
    def accent_hover(self) -> str:
        return ACCENT_SOFT_MAP.get(self.accent_color, ("#1D4ED8", "#EFF6FF"))[0]

    @property
    def accent_soft(self) -> str:
        return ACCENT_SOFT_MAP.get(self.accent_color, ("#1D4ED8", "#EFF6FF"))[1]

    def build_qss(self) -> str:
        return render_stylesheet(self.accent_color, self.ui_theme)

    def set_accent(self, accent_color: str, target: QApplication | QWidget | None = None) -> str:
        return self.set_theme(accent_color, self.ui_theme, target=target)

    def set_theme(
        self,
        accent_color: str,
        ui_theme: str = "default",
        target: QApplication | QWidget | None = None,
    ) -> str:
        self.accent_color = accent_color if accent_color in ACCENT_SOFT_MAP else ACCENT_PRIMARY
        self.ui_theme = ui_theme if ui_theme in THEME_PRESETS else "default"
        qss = self.build_qss()
        if target is not None:
            target.setStyleSheet(qss)
        return qss

    def apply(self, target: QApplication | QWidget) -> str:
        qss = self.build_qss()
        target.setStyleSheet(qss)
        return qss


STYLESHEET = render_stylesheet(ACCENT_PRIMARY, "default")
