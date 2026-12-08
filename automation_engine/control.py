"""Run-control hooks used by the automation worker.

The desktop app sets AUTOMATION_CONTROL_DIR. Without it (python main.py) every hook is a no-op
and manual_confirm falls back to input(), so the old behaviour is unchanged.
"""
import json
import os
import time
from pathlib import Path

from .session import StopRun
from .util import log

_DIR = os.getenv("AUTOMATION_CONTROL_DIR")
CONTROL = Path(_DIR) if _DIR else None
RUN_ID = os.getenv("AUTOMATION_RUN_ID", "")

STOP_FLAG = "stop.flag"
CONTINUE_FLAG = "continue.flag"
PHASE_FILE = "phase.json"
_CURRENT_MODE = ""


class GracefulStop(StopRun):
    """Stop was requested from the app. Raised only between deeds."""


def enabled():
    return CONTROL is not None


def stop_requested():
    return CONTROL is not None and (CONTROL / STOP_FLAG).exists()


def check_stop():
    if stop_requested():
        log("Stop requested from the app: stopping at this safe point")
        raise GracefulStop("stop requested")


def set_phase(phase, detail="", mode=None):
    global _CURRENT_MODE
    if mode is not None:
        _CURRENT_MODE = mode
    if CONTROL is None:
        return
    payload = {"phase": phase, "detail": detail, "pid": os.getpid(), "run_id": RUN_ID, "at": time.time()}
    if _CURRENT_MODE:
        payload["mode"] = _CURRENT_MODE
    target = CONTROL / PHASE_FILE
    tmp = target.with_suffix(".tmp")
    for _ in range(5):
        try:
            CONTROL.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, target)
            return
        except OSError:
            time.sleep(0.1)


def manual_confirm(prompt):
    """Block until the person confirms. A stop request does not interrupt this wait."""
    if CONTROL is None:
        input(prompt)
        return
    flag = CONTROL / CONTINUE_FLAG
    flag.unlink(missing_ok=True)
    log(f"WAITING FOR MANUAL SUBMIT: {prompt.strip()}")
    set_phase("waiting_manual", prompt.strip())
    try:
        while not flag.exists():
            time.sleep(0.5)
    finally:
        flag.unlink(missing_ok=True)
        set_phase("running")
    log("Manual submit confirmed from the app")
