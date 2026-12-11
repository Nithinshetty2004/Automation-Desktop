import os
import sys
from pathlib import Path

from dotenv import dotenv_values

APP_NAME = "Automation"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def exe_path() -> Path:
    if is_frozen():
        if sys.argv and sys.argv[0]:
            candidate = Path(sys.argv[0])
            if candidate.is_absolute() and candidate.is_file():
                return candidate.resolve()
        return Path(sys.executable).resolve()
    if sys.argv and sys.argv[0]:
        candidate = Path(sys.argv[0]).resolve()
        if candidate.is_file():
            return candidate
    return app_root() / "app_main.py"


def app_root() -> Path:
    """Folder with the package source (dev) or the installed executable (compiled)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def default_user_data_dir() -> Path:
    """Standard per-user writable data directory outside the installation directory."""
    local_app_data = os.getenv("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return (base / APP_NAME / "data").resolve()


def default_updates_dir(home: Path | None = None) -> Path:
    """Staging directory for downloaded installers inside the selected data root."""
    explicit = os.getenv("AUTOMATION_UPDATES_DIR", "").strip()
    if explicit:
        return Path(explicit).resolve()
    if os.getenv("AUTOMATION_HOME"):
        base_home = Path(home).resolve() if home else home_dir()
        return (base_home / "updates").resolve()
    if is_frozen():
        base_home = Path(home).resolve() if home else home_dir()
        return (base_home / "updates").resolve()
    return (app_root() / "build" / "updates").resolve()


def update_config_file(updates_dir: Path | None = None) -> Path:
    """Non-secret update source metadata config, kept separate from .env credentials."""
    explicit = os.getenv("AUTOMATION_UPDATE_CONFIG", "").strip()
    if explicit:
        return Path(explicit).resolve()
    if updates_dir is not None:
        override = Path(updates_dir) / "update_config.json"
        if override.is_file():
            return override
    return (app_root() / "config" / "update_config.json").resolve()


def home_dir() -> Path:
    """Working folder of user runtime data (.env, xlsx files, downloads, returned_data, crops, logs)."""
    env = os.getenv("AUTOMATION_HOME")
    if env:
        return Path(env).resolve()
    if is_frozen():
        from .data_location import DataLocationService

        return DataLocationService().current_home
    return (app_root() / "data").resolve()


def resources_dir() -> Path:
    return app_root() / "resources"


def resource_path(name: str | Path) -> Path:
    rel = Path(name)
    for candidate in (resources_dir() / rel, app_root() / rel):
        if candidate.exists():
            return candidate
    return resources_dir() / rel


def asset(name: str) -> Path:
    for candidate in (
        resources_dir() / "icons" / name,
        resources_dir() / name,
        app_root() / "assets" / name,
    ):
        if candidate.exists():
            return candidate
    return resources_dir() / "icons" / name


def worker_command() -> list[str]:
    if is_frozen():
        return [str(exe_path()), "--worker"]
    return [sys.executable, "-m", "app.main", "--worker"]


def batch_worker_command() -> list[str]:
    if is_frozen():
        return [str(exe_path()), "--batch-worker"]
    return [sys.executable, "-m", "app.main", "--batch-worker"]


def processor_command(*extra_args: str) -> list[str]:
    if is_frozen():
        return [str(exe_path()), "--processor", *extra_args]
    return [sys.executable, "-m", "app.main", "--processor", *extra_args]


def runtime_working_dir(home: Path) -> Path:
    """Keep module-based development subprocesses rooted where the app package is importable."""
    return Path(home).resolve() if is_frozen() else app_root()


class Paths:
    def __init__(self, home=None):
        self.home = Path(home).resolve() if home else home_dir()

    @property
    def env_file(self) -> Path:
        return self.home / ".env"

    @property
    def env_example_file(self) -> Path:
        for candidate in (
            self.home / ".env.example",
            app_root() / "config" / ".env.example",
            app_root() / ".env.example",
        ):
            if candidate.exists():
                return candidate
        return app_root() / "config" / ".env.example"

    @property
    def worklist_file(self) -> Path:
        return self.home / "worklist.xlsx"

    @property
    def thana_file(self) -> Path:
        return self.home / "THANA_NO.xlsx"

    @property
    def backups_dir(self) -> Path:
        return self.home / "backups"

    @property
    def control_dir(self) -> Path:
        return self.home / "control"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def app_log_file(self) -> Path:
        return self.logs_dir / "app.log"

    @property
    def access_dir(self) -> Path:
        return self.home / "access"

    @property
    def captcha_dir(self) -> Path:
        return self.home / "captcha"

    @property
    def updates_dir(self) -> Path:
        return default_updates_dir(self.home)

    @property
    def update_config_path(self) -> Path:
        return update_config_file(self.updates_dir)

    @property
    def report_file(self) -> Path:
        """state.py writes this under returned_data inside the runtime home folder."""
        return self.returned_dir / "processing_report.csv"

    def env_values(self) -> dict[str, str]:
        return {k: v for k, v in dotenv_values(self.env_file).items() if v is not None} if self.env_file.exists() else {}

    def _dir(self, key: str, default: str) -> Path:
        raw = self.env_values().get(key, "").strip() or default
        p = Path(raw)
        return p.resolve() if p.is_absolute() else (self.home / p).resolve()

    @property
    def returned_dir(self) -> Path:
        return self._dir("RETURNED_DIR", "returned_data")

    @property
    def out_dir(self) -> Path:
        return self._dir("OUT_DIR", "downloads")

    @property
    def chrome_profile_dir(self) -> Path:
        return self._dir("CHROME_PROFILE_DIR", "chrome_profile")

    @property
    def processor_dir(self) -> Path:
        return self._dir("PROCESSOR_DIR", "data_process")

    @property
    def processor_output_dir(self) -> Path:
        return self.home / "output"

    @property
    def crops_dir(self) -> Path:
        explicit = os.getenv("AUTOMATION_CROPS_DIR", "").strip()
        if explicit:
            p = Path(explicit)
            return p.resolve() if p.is_absolute() else (self.home / p).resolve()
        return (self.home / "crops").resolve()

    @property
    def system_id(self) -> str:
        return self.env_values().get("SYSTEM_ID", "").strip()

    @property
    def deed_no(self) -> str:
        return self.env_values().get("DEED_NO", "").strip()

    def ensure_runtime_dirs(self) -> None:
        for directory in (
            self.home,
            self.out_dir,
            self.returned_dir,
            self.crops_dir,
            self.chrome_profile_dir,
            self.logs_dir,
            self.backups_dir,
            self.access_dir,
            self.control_dir,
            self.captcha_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def seed_env_if_missing(self) -> bool:
        """Create default .env from config/.env.example ONLY when missing; never overwrite user config."""
        if self.env_file.exists():
            return False
        example = self.env_example_file
        if not example.is_file():
            return False
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.env_file.with_name(".env.seed.tmp")
        tmp.write_bytes(example.read_bytes())
        os.replace(tmp, self.env_file)
        return True
