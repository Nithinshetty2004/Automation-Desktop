import os
import sys
from pathlib import Path

from dotenv import dotenv_values

APP_NAME = "Automation"
_EXE = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] else Path.cwd()


def is_frozen():
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def app_root():
    """Folder with the code (dev) or the exe (compiled)."""
    return _EXE.parent if is_frozen() else Path(__file__).resolve().parents[2]


def home_dir():
    """Working folder of the automation: .env, xlsx files, downloads, returned_data, chrome_profile."""
    env = os.getenv("AUTOMATION_HOME")
    if env:
        return Path(env).resolve()
    return app_root() / "data" if is_frozen() else app_root()


def asset(name):
    return app_root() / "assets" / name


def worker_command():
    if is_frozen():
        return [str(_EXE), "--worker"]
    return [sys.executable, str(app_root() / "app_main.py"), "--worker"]


class Paths:
    def __init__(self, home=None):
        self.home = Path(home) if home else home_dir()

    @property
    def env_file(self):
        return self.home / ".env"

    @property
    def env_example_file(self):
        candidate = self.home / ".env.example"
        if candidate.exists():
            return candidate
        return app_root() / ".env.example"

    @property
    def worklist_file(self):
        return self.home / "worklist.xlsx"

    @property
    def thana_file(self):
        return self.home / "THANA_NO.xlsx"

    @property
    def backups_dir(self):
        return self.home / "backups"

    @property
    def control_dir(self):
        return self.home / "control"

    @property
    def logs_dir(self):
        return self.home / "logs"

    @property
    def app_log_file(self):
        return self.logs_dir / "app.log"

    @property
    def report_file(self):
        """state.py writes this relative to the working folder, whatever RETURNED_DIR says."""
        return self.home / "returned_data" / "processing_report.csv"

    def env_values(self):
        return {k: v for k, v in dotenv_values(self.env_file).items() if v is not None} if self.env_file.exists() else {}

    def _dir(self, key, default):
        return (self.home / self.env_values().get(key, default)).resolve()

    @property
    def returned_dir(self):
        return self._dir("RETURNED_DIR", "returned_data")

    @property
    def out_dir(self):
        return self._dir("OUT_DIR", "downloads")

    @property
    def processor_dir(self):
        return self._dir("PROCESSOR_DIR", "data_process")

    @property
    def crops_dir(self):
        return self.processor_dir / "crops"

    @property
    def system_id(self):
        return self.env_values().get("SYSTEM_ID", "").strip()

    @property
    def deed_no(self):
        return self.env_values().get("DEED_NO", "").strip()
