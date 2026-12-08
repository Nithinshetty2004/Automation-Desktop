NAVY = "#0f3a63"
TEAL = "#1fa5c9"
ORANGE = "#f57c1f"

STATE_STYLE = {
    "stopped": ("Stopped", "#6b7280"),
    "starting": ("Starting", "#d99a00"),
    "running": ("Running", "#1f9d55"),
    "waiting_manual": ("Waiting for manual submit", ORANGE),
    "stopping": ("Stopping after current deed", "#d99a00"),
}

STYLESHEET = f"""
QWidget {{ font-family: "Segoe UI", sans-serif; font-size: 10pt; }}
QMainWindow, QTabWidget::pane {{ background: #f4f6f9; }}
QTabWidget::pane {{ border: 1px solid #d5dbe3; border-radius: 6px; top: -1px; }}
QTabBar::tab {{ padding: 8px 18px; margin-right: 2px; background: #e6ebf1; border-top-left-radius: 6px; border-top-right-radius: 6px; }}
QTabBar::tab:selected {{ background: white; color: {NAVY}; font-weight: 600; }}
QFrame#card {{ background: white; border: 1px solid #d5dbe3; border-radius: 8px; }}
QFrame#banner_pending {{ background: #fff7ed; border: 1px solid #fdba74; border-radius: 8px; }}
QFrame#banner_danger {{ background: #fef2f2; border: 1px solid #fca5a5; border-radius: 8px; }}
QFrame#banner_info {{ background: #eff6ff; border: 1px solid #93c5fd; border-radius: 8px; }}
QLabel#title {{ font-size: 16pt; font-weight: 700; color: {NAVY}; }}
QLabel#section_title {{ font-size: 11.5pt; font-weight: 700; color: {NAVY}; }}
QLabel#muted {{ color: #6b7280; }}
QLabel#key {{ color: #6b7280; }}
QLabel#value {{ font-weight: 600; color: #1f2937; }}
QLabel#error {{ color: #b42318; font-size: 9pt; font-weight: 600; }}
QLabel#ok {{ color: #1f9d55; font-size: 9pt; font-weight: 600; }}
QLabel#badge_locked {{ background: #f3f4f6; color: #4b5563; border: 1px solid #d1d5db; border-radius: 4px; padding: 2px 8px; font-size: 9pt; font-weight: 600; }}
QLabel#badge_unlocked {{ background: #ecfdf5; color: #047857; border: 1px solid #6ee7b7; border-radius: 4px; padding: 2px 8px; font-size: 9pt; font-weight: 600; }}
QLineEdit, QComboBox {{ padding: 5px 8px; border: 1px solid #c3ccd8; border-radius: 5px; background: white; color: #1f2937; }}
QComboBox {{ padding-right: 24px; }}
QComboBox:hover {{ border-color: #93a3b8; }}
QComboBox QAbstractItemView {{ background-color: white; color: #1f2937; border: 1px solid #c3ccd8; selection-background-color: {NAVY}; selection-color: white; outline: 0; }}
QComboBox QAbstractItemView::item {{ padding: 6px 10px; min-height: 22px; }}
QLineEdit:read-only {{ background: #f3f4f6; color: #4b5563; }}
QLineEdit[invalid="true"] {{ border: 1px solid #dc2626; background: #fef2f2; }}
QScrollArea {{ border: none; background: transparent; }}
QPushButton {{ padding: 8px 18px; border-radius: 6px; border: 1px solid #c3ccd8; background: white; }}
QPushButton:hover {{ background: #eef2f7; }}
QPushButton:disabled {{ color: #a0a8b4; background: #f1f3f6; }}
QPushButton#small {{ padding: 4px 10px; font-size: 9pt; }}
QPushButton#primary {{ background: {NAVY}; color: white; border: none; font-weight: 600; }}
QPushButton#primary:hover {{ background: #154a7d; }}
QPushButton#primary:disabled {{ background: #9fb2c6; }}
QPushButton#accent {{ background: {ORANGE}; color: white; border: none; font-weight: 600; }}
QPushButton#accent:hover {{ background: #e06c12; }}
QPushButton#danger {{ color: #b42318; border-color: #e4b4af; }}
QPlainTextEdit {{ background: #0e1621; color: #d6e2f0; font-family: Consolas, "Cascadia Mono", monospace; font-size: 9.5pt; border-radius: 6px; padding: 6px; }}
"""
