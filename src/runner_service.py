"""Owner-panel control of the background Agent Executor."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import time

from src.agent_runtime import AgentRuntime
from src.runner_state import RunnerLock, RunnerState, RunnerStateError

PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRESH_SECONDS = 15
_PROCESSES = []


def runner_interpreter():
    """Use pythonw.exe on Windows so the daemon never gets a console window."""
    interpreter = Path(sys.executable)
    if os.name == "nt":
        windowless = interpreter.with_name("pythonw.exe")
        if windowless.is_file():
            return windowless
    return interpreter


def _prune_processes():
    _PROCESSES[:] = [process for process in _PROCESSES
                     if process.poll() is None]


class RunnerServiceError(ValueError):
    pass


class RunnerAlreadyRunning(RunnerServiceError):
    pass


class RunnerLockHeld(RunnerServiceError):
    pass


class RunnerSpawnFailed(RunnerServiceError):
    pass


class RunnerRestartTimeout(RunnerServiceError):
    pass


class RunnerModeInvalid(RunnerServiceError):
    pass


class RunnerService:
    def __init__(self, db_path, runtime_dir, runner_dir, *, clock=None):
        self.db_path = str(db_path)
        self.runtime_dir = Path(runtime_dir)
        self.runner_dir = Path(runner_dir)
        self.log_path = self.runner_dir / "executor.log"
        self.state = RunnerState(self.runner_dir, clock=clock)
        self.state.initialize()
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def _project(self, project_id):
        if not isinstance(project_id, str) or not PROJECT.fullmatch(project_id):
            raise RunnerServiceError("invalid project")
        return project_id

    def _fresh(self, status):
        heartbeat = status.get("heartbeat_at")
        if not heartbeat:
            if status.get("status") == "starting":
                return self._clock() - status.get("updated_at", 0) <= FRESH_SECONDS
            return False
        return self._clock() - heartbeat <= FRESH_SECONDS

    def _counts(self, project_id, fallback):
        try:
            runtime = AgentRuntime(self.runtime_dir)
            jobs = runtime.list_jobs(project_id, limit=1000)
            return (sum(1 for job in jobs if job["state"] == "running"),
                    sum(1 for job in jobs if job["state"] == "queued"))
        except Exception:
            return (fallback.get("active_tasks", 0), fallback.get("queued_tasks", 0))

    def _log_tail(self, lines=15):
        try:
            with self.log_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 8192))
                text = handle.read().decode("utf-8", "replace")
            return "\n".join(text.splitlines()[-lines:])
        except OSError:
            return ""

    def status(self):
        _prune_processes()
        data = self.state.read()
        control, status = data["control"], data["status"]
        heartbeat = status.get("heartbeat_at")
        age = None if heartbeat is None else max(0, self._clock() - heartbeat)
        live = status["status"] in {"running", "blocked", "stopping"} and self._fresh(status)
        active, queued = self._counts(control["project_id"], status)
        started = status.get("started_at")
        uptime = (max(0, self._clock() - started)
                  if live and started else 0)
        return {
            "status": status["status"],
            "live": live,
            "stale": status["status"] in {"running", "blocked", "stopping"} and not live,
            "pid": status.get("pid"),
            "project_id": control["project_id"],
            "backend": status.get("backend") or "synthetic",
            "mode": control.get("mode", "synthetic"),
            "started_at": started,
            "uptime_seconds": uptime,
            "heartbeat_age": age,
            "active_tasks": active,
            "queued_tasks": queued,
            "last_error": status.get("last_error"),
            "auto_recover": bool(control["auto_recover"]),
            "desired": control["desired"],
            "log_tail": self._log_tail(),
            "runner_dir": str(self.runner_dir),
            "runtime_dir": str(self.runtime_dir),
            "db_path": self.db_path,
            "db_exists": Path(self.db_path).is_file(),
            "runner_state_exists": self.state.path.is_file(),
            "lock_present": self.state.lock_path.is_file(),
        }

    def start(self, project_id="cliner24", *, auto_recover=None, mode="synthetic"):
        project_id = self._project(project_id)
        if mode not in {"synthetic", "real"}:
            raise RunnerModeInvalid("invalid executor mode")
        if auto_recover is not None and type(auto_recover) is not bool:
            raise RunnerServiceError("invalid auto recovery flag")
        data = self.state.read()
        status = data["status"]
        if status["status"] in {"running", "blocked", "stopping", "starting"} and self._fresh(status):
            raise RunnerAlreadyRunning("executor already running")
        probe = RunnerLock(self.state.lock_path)
        if not probe.acquire():
            raise RunnerLockHeld("executor lock is still held")
        probe.release()
        self.state.request_run(project_id, auto_recover, mode=mode)
        self.state.mark_starting(project_id)
        self.runner_dir.mkdir(parents=True, exist_ok=True)
        command = [
            str(runner_interpreter()), "-m", "src.agent_runner",
            "--db-path", self.db_path,
            "--runtime-dir", str(self.runtime_dir),
            "--runner-dir", str(self.runner_dir),
            "--project", project_id, "--mode", mode,
            "--log-file", str(self.log_path),
        ]
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
        stdout = open(self.log_path, "ab")
        try:
            process = subprocess.Popen(
                command, cwd=str(PROJECT_ROOT), env=environment,
                stdin=subprocess.DEVNULL, stdout=stdout,
                stderr=subprocess.STDOUT, close_fds=True, creationflags=flags)
            _prune_processes()
            _PROCESSES.append(process)
        except Exception as error:
            self.state.mark_error(type(error).__name__)
            raise RunnerSpawnFailed("executor process could not be started") from error
        finally:
            stdout.close()
        try:
            exit_code = process.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            exit_code = None
        if exit_code is not None and exit_code != 0:
            self.state.mark_error(f"executor exited with code {exit_code}")
            raise RunnerSpawnFailed(f"executor exited with code {exit_code}")
        result = self.status()
        if result["status"] == "error":
            raise RunnerSpawnFailed(result.get("last_error") or "executor failed to start")
        return result

    def stop(self):
        self.state.request_stop()
        return self.status()

    def restart(self, project_id="cliner24", *, auto_recover=None,
                mode="synthetic", timeout=15):
        self.state.request_stop(restart=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = self.state.read()["status"]
            if status["status"] in {"stopped", "error"} or not self._fresh(status):
                break
            time.sleep(0.1)
        else:
            raise RunnerRestartTimeout("executor did not stop in time")
        return self.start(project_id, auto_recover=auto_recover, mode=mode)

    def set_auto_recover(self, enabled):
        return self.state.set_auto_recover(enabled)
