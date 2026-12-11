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
