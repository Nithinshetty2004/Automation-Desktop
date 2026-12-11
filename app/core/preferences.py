from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

ACCENT_PALETTE: list[tuple[str, str, str]] = [
    ("Royal Blue", "#2563EB", "#1D4ED8"),
    ("Indigo", "#4F46E5", "#4338CA"),
    ("Deep Teal", "#0F766E", "#0D5C56"),
    ("Slate", "#334155", "#1E293B"),
]
THEME_PALETTE: list[tuple[str, str]] = [
    ("Default Light (Classic)", "default"),
    ("Modern Glass Cover (Frosted Slate)", "modern_glass"),
    ("Modern Nordic Glass (Emerald Mist)", "modern_nordic"),
    ("Modern Porcelain Glass (Warm Ivory)", "modern_porcelain"),
]
VALID_ACCENTS = {hex_code: hover for _name, hex_code, hover in ACCENT_PALETTE}
VALID_THEMES = {key for _name, key in THEME_PALETTE}
VALID_PAGE_SIZES = (25, 50, 100, 200)


@dataclass
class UserPreferences:
    accent_color: str = "#2563EB"
    ui_theme: str = "default"
    sidebar_collapsed: bool = False
    notifications_enabled: bool = True
    toast_worker_events: bool = True
    auto_check_updates_on_start: bool = True
    default_page_size: int = 50
    terminal_follow_output: bool = True
    terminal_font_size: int = 10
    last_page: str = "overview"

    def normalized(self) -> "UserPreferences":
        accent = self.accent_color if self.accent_color in VALID_ACCENTS else "#2563EB"
        ui_theme = self.ui_theme if self.ui_theme in VALID_THEMES else "default"
        page_size = int(self.default_page_size) if int(self.default_page_size) in VALID_PAGE_SIZES else 50
        font_sz = max(8, min(16, int(self.terminal_font_size)))
        return UserPreferences(
            accent_color=accent,
            ui_theme=ui_theme,
            sidebar_collapsed=bool(self.sidebar_collapsed),
            notifications_enabled=bool(self.notifications_enabled),
            toast_worker_events=bool(self.toast_worker_events),
            auto_check_updates_on_start=bool(self.auto_check_updates_on_start),
            default_page_size=page_size,
            terminal_follow_output=bool(self.terminal_follow_output),
            terminal_font_size=font_sz,
            last_page=str(self.last_page or "overview"),
        )


class PreferencesService:
    """Stores UI & desktop preferences in data/preferences.json (never .env)."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self.path = self.home / "preferences.json"

    def load(self) -> UserPreferences:
        if not self.path.is_file():
            return UserPreferences()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return UserPreferences()
        if not isinstance(raw, dict):
            return UserPreferences()
        defaults = UserPreferences()
        return UserPreferences(
            accent_color=str(raw.get("accent_color", defaults.accent_color)),
            ui_theme=str(raw.get("ui_theme", defaults.ui_theme)),
            sidebar_collapsed=bool(raw.get("sidebar_collapsed", defaults.sidebar_collapsed)),
            notifications_enabled=bool(raw.get("notifications_enabled", defaults.notifications_enabled)),
            toast_worker_events=bool(raw.get("toast_worker_events", defaults.toast_worker_events)),
            auto_check_updates_on_start=bool(
                raw.get("auto_check_updates_on_start", defaults.auto_check_updates_on_start)
            ),
            default_page_size=int(raw.get("default_page_size", defaults.default_page_size) or 50),
            terminal_follow_output=bool(raw.get("terminal_follow_output", defaults.terminal_follow_output)),
            terminal_font_size=int(raw.get("terminal_font_size", defaults.terminal_font_size) or 10),
            last_page=str(raw.get("last_page", defaults.last_page)),
        ).normalized()

    def save(self, prefs: UserPreferences) -> UserPreferences:
        clean = prefs.normalized()
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(asdict(clean), indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            raise
        return clean
