from __future__ import annotations

# Core restrained enterprise light palette
BG_APP = "#F5F7FA"
BG_SURFACE = "#FFFFFF"
BG_SUBTLE = "#F8FAFC"
BG_HOVER = "#F1F5F9"
BG_INPUT = "#FFFFFF"
BG_INPUT_READONLY = "#F8FAFC"

TEXT_PRIMARY = "#172033"
TEXT_SECONDARY = "#64748B"
TEXT_MUTED = "#94A3B8"

BORDER_SUBTLE = "#E5EAF0"
BORDER_INPUT = "#CBD5E1"
BORDER_STRONG = "#94A3B8"

ACCENT_PRIMARY = "#2563EB"
ACCENT_HOVER = "#1D4ED8"
ACCENT_SOFT = "#EFF6FF"
ACCENT_TEXT = "#1D4ED8"

SUCCESS = "#16A34A"
SUCCESS_BG = "#F0FDF4"
SUCCESS_BORDER = "#BBF7D0"

WARNING = "#D97706"
WARNING_BG = "#FFFBEB"
WARNING_BORDER = "#FDE68A"

ERROR = "#DC2626"
ERROR_BG = "#FEF2F2"
ERROR_BORDER = "#FECACA"

INFO = "#0284C7"
INFO_BG = "#F0F9FF"
INFO_BORDER = "#BAE6FD"

# Backward-compatible aliases
NAVY = "#172033"
TEAL = "#0284C7"
ORANGE = "#D97706"

# Status display semantics (preserving legacy label text cleanly while adding pill variants)
STATE_STYLE: dict[str, tuple[str, str]] = {
    "stopped": ("Stopped", TEXT_SECONDARY),
    "starting": ("Starting", INFO),
    "running": ("Running", SUCCESS),
    "waiting_manual": ("Waiting for manual submission", WARNING),
    "stopping": ("Stop pending", WARNING),
    "restarting": ("Restart pending", INFO),
    "error": ("Error", ERROR),
}

DEED_STATUS_STYLE: dict[str, tuple[str, str, str, str]] = {
    "submitted": ("Success", SUCCESS, SUCCESS_BG, SUCCESS_BORDER),
    "success": ("Success", SUCCESS, SUCCESS_BG, SUCCESS_BORDER),
    "needs_review": ("Needs Review", WARNING, WARNING_BG, WARNING_BORDER),
    "extraction_failed": ("Extraction Failed", ERROR, ERROR_BG, ERROR_BORDER),
    "failed": ("Failed", ERROR, ERROR_BG, ERROR_BORDER),
    "error": ("Failed", ERROR, ERROR_BG, ERROR_BORDER),
    "in_progress": ("Processing", INFO, INFO_BG, INFO_BORDER),
    "processing": ("Processing", INFO, INFO_BG, INFO_BORDER),
    "pending": ("Pending", TEXT_SECONDARY, BG_SUBTLE, BORDER_SUBTLE),
}

ACCENT_SOFT_MAP: dict[str, tuple[str, str]] = {
    "#2563EB": ("#1D4ED8", "#EFF6FF"),
    "#4F46E5": ("#4338CA", "#EEF2FF"),
    "#0F766E": ("#0D5C56", "#F0FDFA"),
    "#334155": ("#1E293B", "#F1F5F9"),
}

THEME_PRESETS: dict[str, dict[str, str]] = {
    "default": {
        "BG_APP": "#F5F7FA",
        "BG_SURFACE": "#FFFFFF",
        "BG_INPUT": "#FFFFFF",
        "BG_SUBTLE": "#F8FAFC",
        "BG_HOVER": "#F1F5F9",
        "TEXT_PRIMARY": "#172033",
        "TEXT_BODY": "#475569",
        "TEXT_SECONDARY": "#64748B",
        "TEXT_MUTED": "#94A3B8",
        "BORDER_SUBTLE": "#E5EAF0",
        "BORDER_INPUT": "#CBD5E1",
        "BORDER_STRONG": "#94A3B8",
        "PRIMARY_DISABLED": "#93C5FD",
        "CARD_RADIUS": "8px",
    },
    "modern_glass": {
        "BG_APP": "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #E8EFFA, stop:0.55 #F1F5FC, stop:1 #E4ECF8)",
        "BG_SURFACE": "rgba(255, 255, 255, 226)",
        "BG_INPUT": "#FFFFFF",
        "BG_SUBTLE": "rgba(241, 246, 253, 212)",
        "BG_HOVER": "#E4EDF9",
        "TEXT_PRIMARY": "#0F172A",
        "TEXT_BODY": "#334155",
        "TEXT_SECONDARY": "#475569",
        "TEXT_MUTED": "#64748B",
        "BORDER_SUBTLE": "#D3DFEE",
        "BORDER_INPUT": "#BFCEE3",
        "BORDER_STRONG": "#8CA3BF",
        "PRIMARY_DISABLED": "#9DBCFB",
        "CARD_RADIUS": "10px",
    },
    "modern_nordic": {
        "BG_APP": "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #E6F1F3, stop:0.6 #EFF6F7, stop:1 #E1EEF0)",
        "BG_SURFACE": "rgba(255, 255, 255, 226)",
        "BG_INPUT": "#FFFFFF",
        "BG_SUBTLE": "rgba(239, 247, 248, 214)",
        "BG_HOVER": "#DFECEE",
        "TEXT_PRIMARY": "#0F2024",
        "TEXT_BODY": "#2E454B",
        "TEXT_SECONDARY": "#4B646B",
        "TEXT_MUTED": "#6B838A",
        "BORDER_SUBTLE": "#CCE0E3",
        "BORDER_INPUT": "#B4CFD3",
        "BORDER_STRONG": "#82A3A9",
        "PRIMARY_DISABLED": "#8DC5BE",
        "CARD_RADIUS": "10px",
    },
    "modern_porcelain": {
        "BG_APP": "qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #F3EFE8, stop:0.55 #F8F5F0, stop:1 #EEE9DF)",
        "BG_SURFACE": "rgba(255, 253, 250, 230)",
        "BG_INPUT": "#FFFEFC",
        "BG_SUBTLE": "rgba(247, 243, 236, 216)",
        "BG_HOVER": "#EDE6DA",
        "TEXT_PRIMARY": "#1C1917",
        "TEXT_BODY": "#44403C",
        "TEXT_SECONDARY": "#57534E",
        "TEXT_MUTED": "#78716C",
        "BORDER_SUBTLE": "#E2DBD0",
        "BORDER_INPUT": "#CCC3B4",
        "BORDER_STRONG": "#9E9382",
        "PRIMARY_DISABLED": "#A5B4FC",
        "CARD_RADIUS": "10px",
    },
}
