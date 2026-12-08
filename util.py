import os
import sys
import time
from pathlib import Path

from app.core.applog import LogService, infer_severity, normalize_severity, redact_secrets

RUN_ID = os.getenv("AUTOMATION_RUN_ID") or time.strftime("%Y%m%d_%H%M%S")

_context = {
    "volume": "",
    "deed": "",
    "mode": "",
    "system_id": os.getenv("SYSTEM_ID", "").strip(),
    "run_id": RUN_ID,
}
_service = None


def _resolve_logs_dir() -> Path:
    explicit = os.getenv("AUTOMATION_LOG_DIR")
    if explicit:
        return Path(explicit).resolve()
    home = os.getenv("AUTOMATION_HOME")
    if home:
        return Path(home).resolve() / "logs"
    returned = os.getenv("RETURNED_DIR")
    if returned and Path(returned).is_absolute():
        return Path(returned).resolve().parent / "logs"
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return Path(sys.argv[0]).resolve().parent / "data" / "logs"
    return Path.cwd() / "logs"


def _resolve_env_path() -> Path:
    home = os.getenv("AUTOMATION_HOME")
    if home:
        return Path(home).resolve() / ".env"
    return Path.cwd() / ".env"


def _get_service() -> LogService:
    global _service
    target_dir = _resolve_logs_dir()
    if _service is None or _service.logs_dir != target_dir:
        _service = LogService(target_dir, env_path=_resolve_env_path())
    return _service


def set_context(volume=None, deed=None, mode=None, system_id=None, run_id=None):
    """Tag every following log line. Pass '' to clear a value, None to leave it unchanged."""
    if volume is not None:
        _context["volume"] = str(volume)
    if deed is not None:
        _context["deed"] = str(deed)
    if mode is not None:
        _context["mode"] = str(mode)
    if system_id is not None:
        _context["system_id"] = str(system_id)
    if run_id is not None:
        _context["run_id"] = str(run_id)


def _step(msg):
    head = msg.split(":", 1)[0].strip()
    if ":" in msg and 0 < len(head) <= 40:
        return head
    return " ".join(msg.split()[:3])


def log(msg, level=None, step=None, category="execution"):
    svc = _get_service()
    raw = str(msg)
    safe_msg = redact_secrets(raw, svc._secrets())
    sev = normalize_severity(level) if level else infer_severity(raw)
    resolved_step = step if step is not None else _step(safe_msg)

    print(f"[{time.strftime('%H:%M:%S')}] {safe_msg}", flush=True)
    svc.write(
        message=safe_msg,
        level=sev,
        category=category,
        system_id=_context["system_id"] or None,
        run_id=_context["run_id"] or RUN_ID,
        volume=_context["volume"],
        deed=_context["deed"],
        step=resolved_step,
        mode=_context["mode"],
    )


def on_dialog(dialog):
    log(f"Portal alert: {dialog.message}")
    dialog.accept()
