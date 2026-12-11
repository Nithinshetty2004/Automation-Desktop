import codecs
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import psutil

from . import runstatus
from .paths import Paths, batch_worker_command, runtime_working_dir, worker_command

STOP_FLAG = "stop.flag"
CONTINUE_FLAG = "continue.flag"
PHASE_FILE = "phase.json"
WORKER_FILE = "worker.json"
KEEP_TERMINAL_LOGS = 30


class RunState(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    WAITING_MANUAL = "waiting_manual"
    STOPPING = "stopping"


@dataclass
class Snapshot:
    state: RunState = RunState.STOPPED
    stop_requested: bool = False
    pid: int = 0
    started_at: float = 0.0
    exit_code: object = None
    system_id: str = ""
    processing_mode: str = "Normal Worklist"
    selected_deed: str = ""
    volume: str = ""
    deed: str = ""
    last_message: str = ""
    last_time: str = ""
    deed_counts: dict = field(default_factory=dict)
    volume_counts: dict = field(default_factory=dict)
    execution_kind: str = "sync"
    batch_stage: str = ""


def _locked(fn):
    def wrapper(self, *a, **kw):
        with self._lock:
            return fn(self, *a, **kw)
    wrapper.__name__ = fn.__name__
    return wrapper


class Controller:
    """Starts, stops and watches the automation worker. No Qt: the UI polls it."""

    def __init__(self, paths=None, command=None, batch_command=None):
        self.paths = paths or Paths()
        self._command = command
        self._batch_command = batch_command
        self._lock = threading.RLock()
        self._popen = None
        self._proc = None
        self._info = {}
        self._log_path = None
        self._offset = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.last_exit_code = None
        self._counts = ({}, {})
        self._attach_existing()

    # ---- process bookkeeping -------------------------------------------
    @property
    def _ctl(self):
        return self.paths.control_dir

    def _read_json(self, name):
        try:
            return json.loads((self._ctl / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _attach_existing(self):
        info = self._read_json(WORKER_FILE)
        pid = info.get("pid")
        if not pid:
            return
        try:
            proc = psutil.Process(pid)
            if abs(proc.create_time() - info.get("create_time", 0)) < 2 and proc.status() != psutil.STATUS_ZOMBIE:
                self._proc, self._info = proc, info
                self._log_path = self.paths.home / info["log_file"] if info.get("log_file") else None
        except psutil.Error:
            pass

    def _alive(self):
        if self._popen is not None:
            if self._popen.poll() is None:
                return True
            self.last_exit_code = self._popen.returncode
            self._popen = self._proc = None
            return False
        if self._proc is not None:
            try:
                if self._proc.is_running() and self._proc.status() != psutil.STATUS_ZOMBIE:
                    return True
            except psutil.Error:
                pass
            self._proc = None
        return False

    def _clear_flags(self):
        for name in (STOP_FLAG, CONTINUE_FLAG):
            (self._ctl / name).unlink(missing_ok=True)

    def _phase(self):
        ph = self._read_json(PHASE_FILE)
        return ph if ph.get("run_id") == self._info.get("run_id") else {}

    # ---- commands -------------------------------------------------------
    @_locked
    def start(self):
        if self._alive():
            raise RuntimeError("The automation is already running.")
        self._ctl.mkdir(parents=True, exist_ok=True)
        self.paths.logs_dir.mkdir(parents=True, exist_ok=True)
        self._clear_flags()
        (self._ctl / PHASE_FILE).unlink(missing_ok=True)

        run_id = uuid.uuid4().hex
        deed_no = self.paths.deed_no
        proc_mode = f"Specific Deed: {deed_no}" if deed_no else "Normal Worklist"
        log_file = self.paths.logs_dir / f"terminal_{time.strftime('%Y%m%d_%H%M%S')}.log"
        env = {
            **os.environ,
            "AUTOMATION_HOME": str(self.paths.home),
            "AUTOMATION_CONTROL_DIR": str(self._ctl),
            "AUTOMATION_LOG_DIR": str(self.paths.logs_dir),
            "AUTOMATION_RUN_ID": run_id,
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        command = self._command or worker_command()
        working_dir = runtime_working_dir(self.paths.home)
        with open(log_file, "ab") as out:
            try:
                self._popen = subprocess.Popen(
                    command, cwd=working_dir, env=env,
                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **kwargs,
                )
            except FileNotFoundError as exc:
                executable = Path(command[0])
                raise FileNotFoundError(
                    f"Could not start worker: executable={executable} "
                    f"(exists={executable.is_file()}), working directory={working_dir} "
                    f"(exists={working_dir.is_dir()}). {exc}"
                ) from exc
        self._proc = psutil.Process(self._popen.pid)
        self._info = {
            "pid": self._popen.pid, "create_time": self._proc.create_time(), "run_id": run_id,
            "started_at": time.time(), "log_file": str(log_file.relative_to(self.paths.home)),
            "deed_no": deed_no, "processing_mode": proc_mode,
        }
        (self._ctl / WORKER_FILE).write_text(json.dumps(self._info), encoding="utf-8")
        self._log_path, self._offset = log_file, 0
        self._decoder.reset()
        self.last_exit_code = None
        self._prune_logs()

    @_locked
    def start_batch(self, target_deeds: int | None = None):
        """Launch the modular 3-stage Batch Execution worker without modifying sync start()."""
        if self._alive():
            raise RuntimeError("The automation is already running.")
        if target_deeds is not None and int(target_deeds) < 1:
            raise ValueError("Number of deeds must be a positive integer.")

        self._ctl.mkdir(parents=True, exist_ok=True)
        self.paths.logs_dir.mkdir(parents=True, exist_ok=True)
        self._clear_flags()
        (self._ctl / PHASE_FILE).unlink(missing_ok=True)

        run_id = uuid.uuid4().hex
        deed_count = int(target_deeds) if target_deeds is not None else None
        proc_mode = (
            f"Batch Execution ({deed_count} deed(s))"
            if deed_count is not None
            else "Batch Execution (All .env deeds)"
        )
        log_file = self.paths.logs_dir / f"terminal_{time.strftime('%Y%m%d_%H%M%S')}.log"
        env = {
            **os.environ,
            "AUTOMATION_HOME": str(self.paths.home),
            "AUTOMATION_CONTROL_DIR": str(self._ctl),
            "AUTOMATION_LOG_DIR": str(self.paths.logs_dir),
            "AUTOMATION_RUN_ID": run_id,
            "AUTOMATION_BATCH_DEEDS": str(deed_count) if deed_count is not None else "",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        command = self._batch_command or batch_worker_command()
        working_dir = runtime_working_dir(self.paths.home)
        with open(log_file, "ab") as out:
            try:
                self._popen = subprocess.Popen(
                    command, cwd=working_dir, env=env,
                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **kwargs,
                )
            except FileNotFoundError as exc:
                executable = Path(command[0])
                raise FileNotFoundError(
                    f"Could not start batch worker: executable={executable} "
                    f"(exists={executable.is_file()}), working directory={working_dir} "
                    f"(exists={working_dir.is_dir()}). {exc}"
                ) from exc
        self._proc = psutil.Process(self._popen.pid)
        self._info = {
            "pid": self._popen.pid,
            "create_time": self._proc.create_time(),
            "run_id": run_id,
            "started_at": time.time(),
            "log_file": str(log_file.relative_to(self.paths.home)),
            "deed_no": "",
            "processing_mode": proc_mode,
            "execution_kind": "batch",
        }
        (self._ctl / WORKER_FILE).write_text(json.dumps(self._info), encoding="utf-8")
        self._log_path, self._offset = log_file, 0
        self._decoder.reset()
        self.last_exit_code = None
        self._prune_logs()

    @_locked
    def stop(self):
        """Graceful: the worker finishes the current deed, then exits."""
        if self._alive():
            self._ctl.mkdir(parents=True, exist_ok=True)
            (self._ctl / STOP_FLAG).write_text("1")

    @_locked
    def cancel_stop(self):
        (self._ctl / STOP_FLAG).unlink(missing_ok=True)

    @_locked
    def confirm_manual(self):
        if self._alive():
            self._ctl.mkdir(parents=True, exist_ok=True)
            (self._ctl / CONTINUE_FLAG).write_text("1")

    @_locked
    def force_stop(self):
        """Kill the worker only. Chrome stays open so the portal login survives."""
        pids = {self._info.get("pid"), self._read_json(PHASE_FILE).get("pid")} - {None}
        for pid in pids:
            try:
                psutil.Process(pid).kill()
            except psutil.Error:
                pass
        if self._popen is not None:
            try:
                self._popen.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._alive()
        self._clear_flags()

    # ---- output and status ---------------------------------------------
    def _prune_logs(self):
        logs = sorted(self.paths.logs_dir.glob("terminal_*.log"))
        for old in logs[:-KEEP_TERMINAL_LOGS]:
            try:
                old.unlink()
            except OSError:
                pass

    def _newest_log(self):
        if self._log_path and self._log_path.exists():
            return self._log_path
        logs = sorted(self.paths.logs_dir.glob("terminal_*.log"))
        return logs[-1] if logs else None

    @_locked
    def recent_output(self, max_bytes=64 * 1024):
        """Tail of the newest terminal log, for when the window opens. Moves the read offset to the end."""
        path = self._newest_log()
        if path is None:
            return ""
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - max_bytes))
            data = f.read()
        if self._log_path is None:
            self._log_path = path
        self._offset = size if path == self._log_path else self._offset
        return data.decode("utf-8", "replace")

    @_locked
    def poll(self):
        """Call regularly. Returns terminal text written since the last call."""
        alive = self._alive()
        text = self._read_new()
        if not alive:
            self._clear_flags()
        return text

    def _read_new(self):
        if self._log_path is None or not self._log_path.exists():
            return ""
        with self._log_path.open("rb") as f:
            f.seek(self._offset)
            data = f.read(256 * 1024)
        self._offset += len(data)
        return self._decoder.decode(data)

    @property
    @_locked
    def state(self):
        if not self._alive():
            return RunState.STOPPED
        phase = self._phase().get("phase")
        if phase == "waiting_manual":
            return RunState.WAITING_MANUAL
        if (self._ctl / STOP_FLAG).exists():
            return RunState.STOPPING
        return RunState.RUNNING if phase == "running" else RunState.STARTING

    @_locked
    def snapshot(self):
        state = self.state
        env_deed = self.paths.deed_no
        phase_mode = self._phase().get("mode") if state != RunState.STOPPED else ""
        if state != RunState.STOPPED and (phase_mode or self._info.get("processing_mode")):
            proc_mode = phase_mode or self._info.get("processing_mode", "Normal Worklist")
            selected_deed = "" if proc_mode == "Normal Worklist" else self._info.get("deed_no", "")
            exec_kind = (
                "batch"
                if (self._info.get("execution_kind") == "batch" or str(proc_mode).startswith("Batch"))
                else "sync"
            )
            batch_stage = proc_mode if exec_kind == "batch" else ""
        else:
            selected_deed = env_deed
            proc_mode = f"Specific Deed: {env_deed}" if env_deed else "Normal Worklist"
            exec_kind = "sync"
            batch_stage = ""

        snap = Snapshot(
            state=state,
            stop_requested=state != RunState.STOPPED and (self._ctl / STOP_FLAG).exists(),
            exit_code=self.last_exit_code,
            system_id=self.paths.system_id,
            processing_mode=proc_mode,
            selected_deed=selected_deed,
            execution_kind=exec_kind,
            batch_stage=batch_stage,
        )
        if state != RunState.STOPPED:
            snap.pid = self._info.get("pid", 0)
            snap.started_at = self._info.get("started_at", 0.0)
        row = runstatus.latest_log_entry(self.paths.logs_dir, self.paths.returned_dir)
        if row:
            snap.last_message, snap.last_time = row["message"], row["timestamp"]
            if state != RunState.STOPPED:
                snap.volume, snap.deed = row["volume"], row["deed"]
        counts = runstatus.report_counts(self.paths.report_file)
        if counts is not None:
            self._counts = counts
        snap.deed_counts, snap.volume_counts = self._counts
        return snap
