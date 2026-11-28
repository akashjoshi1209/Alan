"""Alan Supervisor — lifecycle management for the Alan Desktop Runtime.

Responsible for:
* Starting/stopping the Alan runtime subprocess
* Monitoring health and exit codes
* Preventing duplicate instances (PID file)
* Graceful shutdown on signal
* Restart-loop prevention (exponential backoff)
* Structured logging of all lifecycle events
* Exposing runtime status via ``alan supervisor status``

Deliberately LLM-free: it manages process lifecycle only, not reasoning.
The Alan Desktop Runtime (child process) handles all LLM, memory, tool
execution, and TTS functionality.

Usage:
    python -m alan supervisor --start   # start Alan under supervision
    python -m alan supervisor --stop    # stop the supervised Alan
    python -m alan supervisor --status  # report supervisor + runtime status
"""

from __future__ import annotations

import atexit
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CHECK_INTERVAL = 2  # seconds between health polls
DEFAULT_RESTART_BACKOFF_INITIAL = 5  # seconds
DEFAULT_RESTART_BACKOFF_MAX = 60  # seconds
MAX_RESTART_ATTEMPTS = 3  # consecutive automatic restarts before circuit break
STABLE_HEALTH_SECONDS = 60.0  # continuous healthy time required to clear a restart streak

# Paths (relative to ALAN_HOME or CWD)
SUPERVISOR_DIR = Path(__file__).resolve().parent.parent  # <repo root>
PID_FILE = SUPERVISOR_DIR / ".alan-supervisor.pid"
STATE_FILE = SUPERVISOR_DIR / ".alan-supervisor-state.json"
LOG_FILE = SUPERVISOR_DIR / "supervisor.log"

SUPERVISOR_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Simple structured logging to a local file (no external deps)
# ---------------------------------------------------------------------------

_log_level = "INFO"


def _set_loglevel(level: str) -> None:
    global _log_level
    _log_level = level


def _log(level: str, message: str, data: dict | None = None) -> None:
    """Write a structured log line to LOG_FILE."""
    try:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        parts = [f"{ts}", level.upper(), "[SUPERVISOR]", message]
        if data:
            parts.append(json.dumps(data, ensure_ascii=False))
        line = " | ".join(parts)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        try:
            print(f"[{level}] {message}", file=sys.stderr)
        except Exception:
            pass


def info(message: str, data: dict | None = None) -> None:
    _log("INFO", message, data)


def warn(message: str, data: dict | None = None) -> None:
    _log("WARNING", message, data)


def error(message: str, data: dict | None = None) -> None:
    _log("ERROR", message, data)


def debug(message: str, data: dict | None = None) -> None:
    _log("DEBUG", message, data)


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------


@dataclass
class SupervisorState:
    """Persistence state that survives across supervisor restarts."""

    pid: str = ""
    child_pid: str = ""
    last_exit_code: int | None = None
    last_exit_time: float | None = None
    restart_count: int = 0
    restart_streak: int = 0
    last_restart: float | None = None
    status: str = "initialized"  # initialized, running, stopped, error
    reason: str | None = None
    # First timestamp of the current uninterrupted healthy run. Older state
    # files omit this field and are loaded with the default instead.
    healthy_since: float | None = None

    def to_dict(self) -> dict:
        return {
            "pid": self.pid,
            "child_pid": self.child_pid,
            "last_exit_code": self.last_exit_code,
            "last_exit_time": self.last_exit_time,
            "restart_count": self.restart_count,
            "restart_streak": self.restart_streak,
            "last_restart": self.last_restart,
            "status": self.status,
            "reason": self.reason,
            "healthy_since": self.healthy_since,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SupervisorState":
        s = cls()
        for key, val in d.items():
            if hasattr(s, key):
                setattr(s, key, val)
        return s


# ---------------------------------------------------------------------------
# Process lifecycle management
# ---------------------------------------------------------------------------


class ProcessManager:
    """Manages the Alan Runtime child process: spawn, monitor, restart, stop."""

    def __init__(self) -> None:
        self.child_process: Optional[subprocess.Popen] = None
        self._stop_event = False
        self._monitor_thread: Optional[threading.Thread] = None
        self._state = SupervisorState.from_dict(
            self._load_state() if STATE_FILE.exists() else {}
        )

    # -- State persistence ------------------------------------------------

    def _load_state(self) -> dict:
        try:
            with STATE_FILE.open("r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_state(self) -> None:
        try:
            with STATE_FILE.open("w", encoding="utf-8") as f:
                json.dump(self._state.to_dict(), f, indent=2)
        except OSError:
            warn("failed to save supervisor state")

    # -- Instance prevention ----------------------------------------------

    def _acquire_lock(self) -> bool:
        """Prevent duplicate supervisor instances via PID file."""
        try:
            fd = os.open(str(PID_FILE), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            os.close(fd)
            atexit.register(self._release_lock)
            info("instance lock acquired", {"pid": str(os.getpid())})
            return True
        except (OSError, FileExistsError):
            existing_pid = None
            try:
                with open(PID_FILE, "r", encoding="utf-8") as f:
                    existing_pid = f.read().strip()
            except OSError:
                pass
            warn(
                "another supervisor instance appears to be running",
                {"existing_pid": existing_pid, "this_pid": str(os.getpid())},
            )
            # Optional: verify the existing PID is actually alive
            try:
                result = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {existing_pid}"],
                    capture_output=True,
                    text=True,
                )
                if existing_pid not in result.stdout:
                    info("stale PID file; overwriting", {"pid": str(os.getpid())})
                    fd = os.open(str(PID_FILE), os.O_WRONLY | os.O_TRUNC, 0o644)
                    os.write(fd, str(os.getpid()).encode("utf-8"))
                    os.close(fd)
                    atexit.register(self._release_lock)
                    info("instance lock acquired after stale cleanup", {"pid": str(os.getpid())})
                    return True
            except Exception:
                pass
            return False

    def _release_lock(self) -> None:
        try:
            if PID_FILE.exists():
                PID_FILE.unlink()
            info("instance lock released", {"pid": str(os.getpid())})
        except OSError:
            pass

    # -- Child process management -----------------------------------------

    def start_runtime(self, *, from_monitor: bool = False) -> bool:
        """Spawn the Alan runtime as a child process.

        ``from_monitor`` keeps an automatic restart from clearing the circuit
        breaker. An explicit operator start clears it. Returns True if a new
        runtime was started.
        """
        if not from_monitor:
            self._state.restart_streak = 0
            self._state.reason = None
            self._state.healthy_since = None
        if self._state.status == "running" and self.child_process is not None:
            try:
                self.child_process.poll()
                if self.child_process.returncode is None:
                    info("runtime already running", {"child_pid": self._state.child_pid})
                    return False
            except Exception:
                pass

        if self.child_process is not None:
            try:
                self.child_process = None
            except Exception:
                pass

        from alan.config import HOME

        cmd = [sys.executable, "-m", "alan", "chat"]

        info("launching alan runtime", {"cmd": " ".join(cmd), "cwd": str(HOME)})

        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = (
                    getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
            self.child_process = subprocess.Popen(
                cmd,
                cwd=str(HOME),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
        except Exception as exc:
            error("failed to launch alan runtime", {"exc": str(exc)})
            self._state.status = "error"
            self._state.reason = f"launch failure: {exc}"
            self._save_state()
            return False

        self._state.pid = str(os.getpid())
        self._state.child_pid = str(self.child_process.pid)
        self._state.status = "running"
        self._state.last_restart = time.time()
        self._state.healthy_since = None
        self._state.restart_count = self._state.restart_count + 1 if self._state.restart_count else 1
        self._save_state()

        if self._monitor_thread is None or not self._monitor_thread.is_alive():
            self._stop_event = False
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, daemon=True
            )
            self._monitor_thread.start()

        info(
            "alan runtime started",
            {"child_pid": self._state.child_pid, "parent_pid": self._state.pid},
        )
        return True

    def stop_runtime(self, graceful: bool = True) -> None:
        """Request the Alan runtime to shut down."""
        if self.child_process is None or self.child_process.poll() is not None:
            info("no runtime process to stop", {"child_pid": self._state.child_pid})
            return

        info(
            "stopping alan runtime",
            {"child_pid": self._state.child_pid, "graceful": graceful},
        )

        try:
            self.child_process.terminate()
            try:
                self.child_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                info("runtime did not terminate gracefully; force killing", {"child_pid": self._state.child_pid})
                self.child_process.kill()
                self.child_process.wait()
            info("runtime terminated gracefully", {"child_pid": self._state.child_pid})
        except Exception as exc:
            error("error during graceful stop", {"exc": str(exc), "child_pid": self._state.child_pid})
            try:
                self.child_process.kill()
                self.child_process.wait()
            except Exception:
                pass

        self.child_process = None
        self._state.status = "stopped"
        self._state.reason = "supervisor requested stop"
        self._save_state()
        info("alan runtime stopped", {"child_pid": self._state.child_pid})

    # -- Health monitoring --------------------------------------------------

    def _monitor_loop(self) -> None:
        """Periodically check child process health and restart if needed."""
        backoff = DEFAULT_RESTART_BACKOFF_INITIAL
        max_backoff = DEFAULT_RESTART_BACKOFF_MAX

        while not self._stop_event:
            try:
                self._check_health()
            except Exception as exc:
                error("health check exception", {"exc": str(exc)})

            try:
                time.sleep(DEFAULT_CHECK_INTERVAL)
            except InterruptedError:
                pass

            if self.child_process is not None:
                rc = self.child_process.poll()
                if rc is not None:
                    info(
                        "runtime exited unexpectedly",
                        {"child_pid": self._state.child_pid, "exit_code": rc},
                    )
                    self._state.last_exit_code = rc
                    self._state.last_exit_time = time.time()
                    self._state.healthy_since = None
                    self._state.status = "error"
                    self._state.restart_count = self._state.restart_count + 1 if self._state.restart_count else 1
                    self._state.restart_streak += 1
                    self._state.reason = f"runtime exited with code {rc}"
                    self._save_state()

                    if self._state.restart_streak > MAX_RESTART_ATTEMPTS:
                        self._state.reason = (
                            "restart cap reached after "
                            f"{MAX_RESTART_ATTEMPTS} consecutive restarts"
                        )
                        self._save_state()
                        error(
                            "restart cap reached; supervisor stopping",
                            {"restart_streak": self._state.restart_streak},
                        )
                        self._stop_event = True
                        return

                    backoff = min(backoff * 2, max_backoff)
                    time.sleep(max(2, backoff // 2))

                    info(
                        "attempting runtime restart after backoff",
                        {"backoff_seconds": backoff, "restart_count": self._state.restart_count},
                    )
                    self.start_runtime(from_monitor=True)

    def _check_health(self) -> None:
        """Check that the child process is still alive."""
        if self.child_process is None:
            return
        rc = self.child_process.poll()
        if rc is None:
            debug("runtime healthy", {"child_pid": self._state.child_pid})
            if self._state.restart_streak:
                now = time.time()
                if self._state.healthy_since is None:
                    self._state.healthy_since = now
                    self._save_state()
                    return
                healthy_for = now - self._state.healthy_since
                if healthy_for < 0:
                    # Clock moved backwards; start the stability window over.
                    self._state.healthy_since = now
                    self._save_state()
                elif healthy_for >= STABLE_HEALTH_SECONDS:
                    info(
                        "runtime stable; restart streak cleared",
                        {
                            "healthy_seconds": healthy_for,
                            "previous_streak": self._state.restart_streak,
                        },
                    )
                    self._state.restart_streak = 0
                    self._state.healthy_since = None
                    self._save_state()
        else:
            info(
                "runtime already stopped (polled)",
                {"child_pid": self._state.child_pid, "exit_code": rc},
            )

    # -- Public API ---------------------------------------------------------

    def status(self) -> dict:
        """Return current supervisor + runtime status."""
        return {
            "supervisor_status": self._state.status,
            "supervisor_pid": self._state.pid,
            "child_pid": self._state.child_pid,
            "child_exit_code": self._state.last_exit_code,
            "runtime_running": (
                self.child_process is not None and self.child_process.poll() is None
            ),
            "restart_count": self._state.restart_count,
            "restart_streak": self._state.restart_streak,
            "restart_cap": MAX_RESTART_ATTEMPTS,
            "stable_health_seconds": STABLE_HEALTH_SECONDS,
            "healthy_since": self._state.healthy_since,
            "restart_circuit_open": (
                self._state.status == "error"
                and "restart cap" in (self._state.reason or "")
            ),
            "last_exit_time": self._state.last_exit_time,
            "reason": self._state.reason,
        }

    def restart_nowait(self) -> None:
        """Request a restart of the runtime without blocking."""
        if self.child_process is not None and self.child_process.poll() is None:
            info("runtime still running; deferred restart", {"child_pid": self._state.child_pid})
            self._state.status = "restart_pending"
            self._save_state()
        else:
            info("runtime dead; immediate restart scheduled")
            self.start_runtime()


# ---------------------------------------------------------------------------
# CLI entry point: python -m alan supervisor [...]
# ---------------------------------------------------------------------------


def _cli() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Alan Supervisor CLI")
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--start", action="store_true", help="start the alan runtime")
    group.add_argument("--stop", action="store_true", help="stop the supervised alan")
    group.add_argument("--status", action="store_true", help="report status")
    args = parser.parse_args()

    mgr = ProcessManager()

    if not mgr._acquire_lock():
        error("another supervisor instance is already running")
        return 1

    try:
        if args.status:
            s = mgr.status()
            print(json.dumps(s, indent=2))
            return 0

        if args.stop:
            mgr.stop_runtime(graceful=True)
            return 0

        if args.start:
            started = mgr.start_runtime()
            s = mgr.status()
            print(json.dumps(s, indent=2))
            return 0 if started else 1

        # No flag: just show status
        s = mgr.status()
        print(json.dumps(s, indent=2))
        return 0

    finally:
        mgr._release_lock()


if __name__ == "__main__":
    sys.exit(_cli())
