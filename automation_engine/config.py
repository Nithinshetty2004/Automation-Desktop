import os
import shutil
from pathlib import Path

from dotenv import load_dotenv

from app.core.paths import home_dir
from .session import StopRun

_HOME = home_dir()
load_dotenv(_HOME / ".env")

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    str(Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe"),
]


def _optional_env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _find_chrome() -> str:
    configured = _optional_env("CHROME_PATH")
    if configured:
        return configured
    for path in CHROME_CANDIDATES:
        if Path(path).exists():
            return path
    found = shutil.which("chrome") or shutil.which("google-chrome")
    return found or ""


def get_portal_credentials() -> tuple[str, str]:
    """Resolve portal credentials at runtime, failing only when an automation run needs them."""
    load_dotenv(home_dir() / ".env", override=False)
    username = _optional_env("PORTAL_USERNAME")
    password = _optional_env("PORTAL_PASSWORD")
    if not username:
        raise StopRun("Missing PORTAL_USERNAME in .env")
    if not password:
        raise StopRun("Missing PORTAL_PASSWORD in .env")
    return username, password


def get_chrome_path() -> str:
    """Resolve Chrome executable at launch time instead of failing on module import."""
    load_dotenv(home_dir() / ".env", override=False)
    chrome_path = _find_chrome()
    if not chrome_path:
        raise StopRun("Chrome not found. Set CHROME_PATH in .env")
    return chrome_path


BASE_URL = os.getenv("PORTAL_URL", "https://enibandhan.bihar.gov.in").rstrip("/")
LOGIN_URL = f"{BASE_URL}/users/login"
USERNAME = _optional_env("PORTAL_USERNAME")
PASSWORD = _optional_env("PORTAL_PASSWORD")

def _resolve_data_dir(env_key: str, default: str) -> Path:
    raw = os.getenv(env_key, "").strip() or default
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (_HOME / p).resolve()


CHROME_PATH = _find_chrome()
DEBUG_PORT = int(os.getenv("DEBUG_PORT", "9222"))
PROFILE_DIR = _resolve_data_dir("CHROME_PROFILE_DIR", "chrome_profile")
OUT_DIR = _resolve_data_dir("OUT_DIR", "downloads")

TIMEOUT_MS = int(os.getenv("TIMEOUT_MS", "30000"))
LOGIN_WAIT_SECONDS = int(os.getenv("LOGIN_WAIT_SECONDS", "300"))
LOGIN_ATTEMPTS = int(os.getenv("LOGIN_ATTEMPTS", "3"))
AUTO_CAPTCHA = os.getenv("AUTO_CAPTCHA", "false").strip().lower() == "true"