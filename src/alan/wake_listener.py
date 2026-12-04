"""Standalone wake phrase listener for starting Alan while he is closed.

This process runs at logon, independently of the desktop app. When hands-free
wake is enabled, it owns the microphone only while Alan Desktop is not running;
as soon as Alan is up, the recorder is released so the in-app hands-free mode
can own the device instead.
A fresh ``Alan, wake up`` is the only event that launches the desktop app. There
is no watchdog and no automatic relaunch after the user closes Alan.
"""
from __future__ import annotations

import ctypes
import logging
import os
import queue
import re
import subprocess
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from urllib.request import urlopen

from .config import load_settings
from .desktop.hands_free import parse_transcript_line
from .sidecars import listening_on
from .voice import ready as voice_ready
from .voice import recorder_command

logger = logging.getLogger("alan.wake_listener")

ROOT = Path(__file__).resolve().parents[2]

#: Kept in sync with ``alan.desktop.hands_free``: case, punctuation and extra
#: words around "Alan wake up" all count as the same wake phrase.
_WAKE_RE = re.compile(
    r"\balan\b[\s,]*\bwake\b[\s,]*\bup\b[\s,:!.\-]*", re.IGNORECASE
)
_SECRET_RE = re.compile(
    r"\b(?:nvapi-[A-Za-z0-9_-]+|gsk_[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]+"
    r"|[A-Za-z0-9_-]{24,})\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Windows process identity enumeration (stdlib-only via ctypes).
#
# Used by alan_is_running() as the *primary* detection mechanism so the wake
# listener can detect Alan even when its HTTP server is unavailable, and to
# avoid PID-reuse false positives by tracking executable path + creation time.
# ---------------------------------------------------------------------------

if os.name == "nt":
    _kernel32 = ctypes.windll.kernel32

    PROCESS_QUERY_INFORMATION = 0x0400
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(wintypes.ULONG)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    # ntdll for ProcessCommandLineInformation (to distinguish Alan Desktop
    # from the wake listener -- both use .venv\Scripts\python.exe).
    _ntdll = ctypes.windll.ntdll
    _ntdll.NtQueryInformationProcess.restype = wintypes.LONG
    _ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE,  # ProcessHandle
        wintypes.DWORD,   # ProcessInformationClass
        wintypes.LPVOID,  # ProcessInformation
        wintypes.ULONG,   # ProcessInformationLength
        ctypes.POINTER(wintypes.ULONG),  # ReturnLength
    ]

    ProcessCommandLineInformation = 60


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", wintypes.LPWSTR),
    ]


def _query_command_line(handle: wintypes.HANDLE) -> str:
    """Return the command line of a process via NtQueryInformationProcess."""
    try:
        length = wintypes.ULONG(0)
        # First call to get required size.
        _ntdll.NtQueryInformationProcess(
            handle, ProcessCommandLineInformation, None, 0, ctypes.byref(length)
        )
        if length.value == 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length.value // 2 + 1)
        us = UNICODE_STRING()
        us.Length = wintypes.USHORT(length.value)
        us.MaximumLength = wintypes.USHORT(length.value + 2)
        us.Buffer = buffer
        status = _ntdll.NtQueryInformationProcess(
            handle,
            ProcessCommandLineInformation,
            ctypes.byref(us),
            ctypes.sizeof(UNICODE_STRING),
            None,
        )
        if status == 0 and us.Buffer:
            return us.Buffer[: us.Length // 2]
    except Exception:
        pass
    return ""


def _filetime_to_monotonic_ms(ft: wintypes.FILETIME) -> float:
    return ft.dwLowDateTime | (ft.dwHighDateTime << 32)


def _iter_processes() -> list[dict]:
    results: list[dict] = []
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        return results
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    try:
        if not _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return results
        while True:
            pid = entry.th32ProcessID
            exe_name = entry.szExeFile.strip("\x00")
            exe_path = ""
            command_line = ""
            creation_time = 0.0
            handle = _kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
            if handle:
                try:
                    size = wintypes.DWORD(260)
                    buffer = ctypes.create_unicode_buffer(260)
                    if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                        exe_path = buffer.value
                    command_line = _query_command_line(handle)
                    ft_creation = wintypes.FILETIME()
                    ft_dummy = wintypes.FILETIME()
                    if _kernel32.GetProcessTimes(
                        handle,
                        ctypes.byref(ft_creation),
                        ctypes.byref(ft_dummy),
                        ctypes.byref(ft_dummy),
                        ctypes.byref(ft_dummy),
                    ):
                        creation_time = _filetime_to_monotonic_ms(ft_creation)
                except Exception:
                    pass
                finally:
                    _kernel32.CloseHandle(handle)
            results.append({
                "pid": pid,
                "exe_name": exe_name,
                "exe_path": exe_path,
                "command_line": command_line,
                "creation_time": creation_time,
            })
            if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    return results


def find_alan_processes() -> list[dict]:
    """Find Alan Desktop processes by executable path and command line.

    Alan Desktop is launched as ``.venv\\Scripts\\python.exe run_desktop_neon.py``,
    so we look for python.exe processes whose executable path is the Alan
    virtual environment interpreter AND whose command line contains
    ``run_desktop_neon.py``.  The wake listener (also running under the venv
    interpreter) is excluded by PID and by command line.  Sidecar processes
    live under ``env\\tts\\python``, ``env\\whisper\\python``, and
    ``env\\audio\\python`` and are excluded.  This works even when the HTTP
    server is not yet up.
    """
    alan_processes: list[dict] = []
    venv_python = str(ROOT / ".venv" / "Scripts" / "python.exe").lower()
    my_pid = os.getpid()
    for proc in _iter_processes():
        if proc["pid"] == my_pid:
            continue  # Never match ourselves (the wake listener)
        exe_path = proc.get("exe_path", "").lower()
        cmd_line = proc.get("command_line", "").lower()
        if (
            proc.get("exe_name", "").lower() == "python.exe"
            and exe_path == venv_python
            and "run_desktop_neon.py" in cmd_line
        ):
            alan_processes.append(proc)
    return alan_processes


def alan_pid_still_same(pid: int, creation_time: float) -> bool:
    for proc in _iter_processes():
        if proc["pid"] == pid:
            return abs(proc["creation_time"] - creation_time) < 1000.0
    return False


class WakeListenerState(Enum):
    """Explicit microphone ownership lifecycle states.

    WAKE_LISTENING    Closed-state recorder owns the mic, listening for wake.
    WAKE_MATCHED      Wake phrase accepted, one launch transaction starting.
    RELEASING_MICROPHONE  Recorder stopped, mic being released before launch.
    LAUNCHING_ALAN    Launcher in flight; no new wake events accepted.
    ALAN_ACTIVE       Alan Desktop is running; wake listener dormant, no mic.
    WAITING_FOR_ALAN_EXIT  Alan confirmed running; monitoring for termination.
    REACQUIRING_MICROPHONE  Alan exited; about to restart the wake recorder.
    RECOVERING        Recorder exited on its own; bounded backoff before retry.
    STOPPING          Listener is shutting down; releasing all resources.
    ERROR             Unrecoverable state; needs operator intervention.
    """
    WAKE_LISTENING = "wake_listening"
    WAKE_MATCHED = "wake_matched"
    RELEASING_MICROPHONE = "releasing_microphone"
    LAUNCHING_ALAN = "launching_alan"
    ALAN_ACTIVE = "alan_active"
    WAITING_FOR_ALAN_EXIT = "waiting_for_alan_exit"
    REACQUIRING_MICROPHONE = "reacquiring_microphone"
    RECOVERING = "recovering"
    STOPPING = "stopping"
    ERROR = "error"


def _safe_text(value: object) -> str:
    """Short, credential-safe preview for logs and status fields."""
    text = str(value or "").replace("\n", " ").replace("\r", " ")
    return _SECRET_RE.sub("***", text)[:200]


def is_wake_phrase(text: str) -> bool:
    """True when a transcript contains the wake phrase."""
    return bool(_WAKE_RE.search((text or "").strip()))


def alan_is_running(
    url: str = "http://127.0.0.1:8767/api/status",
    *,
    pid: int | None = None,
    creation_time: float | None = None,
) -> bool:
    """True while Alan Desktop is running.

    Process identity is the *primary* detection mechanism: we track Alan's PID
    and creation time so the wake listener can detect Alan even when its HTTP
    server is unavailable, and avoid PID-reuse false positives.  The HTTP
    health check is supplementary readiness information only.
    """
    # ---- Primary: process identity ---------------------------------------
    if pid is not None and creation_time is not None:
        if alan_pid_still_same(pid, creation_time):
            return True
        # PID no longer matches (process exited or was reused): Alan is down.
        return False

    # ---- Fallback: discover Alan by executable path ----------------------
    if os.name == "nt":
        for proc in find_alan_processes():
            if alan_pid_still_same(proc["pid"], proc["creation_time"]):
                return True

    # ---- Supplementary: HTTP health check --------------------------------
    try:
        with urlopen(url, timeout=1.0) as response:  # nosec B310 - loopback
            return int(getattr(response, "status", 200)) == 200
    except Exception:
        return False


def launch_alan_desktop(
    root: Path | None = None,
    process_factory: Callable[..., object] = subprocess.Popen,
) -> bool:
    """Start Alan through the same verified launcher the Start Menu uses."""
    root = Path(root or ROOT)
    powershell = (
        Path(os.environ.get("WINDIR", r"C:\Windows"))
        / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    launcher = root / "scripts" / "alan-desktop.ps1"
    if not powershell.is_file() or not launcher.is_file():
        logger.error("[wake] launcher unavailable: %s", launcher)
        return False
    try:
        process = process_factory(
            [
                str(powershell),
                "-NoProfile",
                "-ExecutionPolicy", "Bypass",
                "-WindowStyle", "Hidden",
                "-File", str(launcher),
            ],
            cwd=str(root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return bool(getattr(process, "poll", lambda: None)() is None)
    except Exception as exc:
        logger.error("[wake] launch failed: %s: %s", type(exc).__name__, exc)
        return False


def ensure_voice_sidecar(
    settings,
    *,
    timeout: float,
    process_factory: Callable[..., object] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    voice_ready_fn: Callable[[object], tuple[bool, str]] = voice_ready,
) -> tuple[bool, str]:
    """Make sure the whisper sidecar is ready before opening the microphone."""
    ok, note = voice_ready_fn(settings)
    if ok:
        return True, note

    parts = urlsplit(settings.base_url or "http://127.0.0.1:8181")
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 8181
    if not listening_on(host, port):
        script = ROOT / "scripts" / "whisper-serve.ps1"
        powershell = (
            Path(os.environ.get("WINDIR", r"C:\Windows"))
            / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        )
        if not script.is_file() or not powershell.is_file():
            return False, "whisper sidecar launcher is missing"
        logger.info("[wake] starting whisper sidecar")
        try:
            process_factory(
                [
                    str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-WindowStyle", "Hidden", "-File", str(script),
                ],
                cwd=str(ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            return False, f"whisper sidecar start failed: {type(exc).__name__}"

    deadline = monotonic() + max(0.0, timeout)
    while monotonic() < deadline:
        sleep(0.25)
        ok, note = voice_ready_fn(settings)
        if ok:
            return True, note
    return False, note


@dataclass(frozen=True)
class WakeListenerConfig:
    poll_interval: float = 1.0
    #: At logon the desktop launcher is starting too. Waiting before the first
    #: recorder prevents two processes from opening the same microphone.
    startup_grace_seconds: float = 20.0
    sidecar_wait_seconds: float = 60.0
    launch_timeout_seconds: float = 90.0
    launch_cooldown_seconds: float = 15.0
    stop_wait_seconds: float = 5.0
    #: Mirror the in-app manager: a recorder that survives a real session earns
    #: a clean failure budget, while immediate repeated exits must give up.
    stable_run_seconds: float = 10.0
    restart_delay: float = 1.0
    max_restarts: int = 3


class WakeListener:
    """Listen while Alan is closed and launch him on a fresh wake phrase."""

    def __init__(
        self,
        *,
        settings=None,
        config: WakeListenerConfig | None = None,
        recorder_factory: Callable[..., object] = subprocess.Popen,
        process_factory: Callable[..., object] = subprocess.Popen,
        alan_running: Callable[[], bool] | None = None,
        launch_alan: Callable[[], bool] | None = None,
        voice_ready_fn: Callable[[object], tuple[bool, str]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        control_path_factory: Callable[[], str] | None = None,
        write_control: Callable[[str, str], bool] | None = None,
        command_builder: Callable[..., list[str]] | None = None,
    ) -> None:
        from .voice import new_control_path, write_stop_request

        self.settings = settings if settings is not None else load_settings().voice
        self.config = config or WakeListenerConfig()
        self._recorder_factory = recorder_factory
        self._process_factory = process_factory
        if alan_running is not None:
            self._alan_running = alan_running
        else:
            # Bound closure that tracks Alan's PID + creation time so process
            # identity is the primary detection mechanism, with HTTP as
            # supplementary readiness information only.
            def _check_alan_running() -> bool:
                # Fast path: check our tracked PID + creation time first.
                if self._alan_pid is not None and self._alan_creation_time is not None:
                    if alan_pid_still_same(self._alan_pid, self._alan_creation_time):
                        return True
                    # PID no longer matches: Alan has exited or PID was reused.
                    self._alan_pid = None
                    self._alan_creation_time = None
                    return False
                # Discovery path: find Alan by executable path.
                for proc in find_alan_processes():
                    self._alan_pid = proc["pid"]
                    self._alan_creation_time = proc["creation_time"]
                    return True
                # Supplementary: HTTP health check.
                return alan_is_running()

            self._alan_running = _check_alan_running
        self._launch_alan = launch_alan or launch_alan_desktop
        self._voice_ready = voice_ready_fn or voice_ready
        self._monotonic = monotonic
        self._sleep = sleep
        self._control_path_factory = control_path_factory or new_control_path
        self._write_control = write_control or write_stop_request
        self._command_builder = command_builder or recorder_command

        self._queue: "queue.Queue[str]" = queue.Queue()
        self._recorder = None
        self._control_path = ""
        self._spawned_at: float | None = None
        self._pump_threads: list[threading.Thread] = []
        self._restart_attempts = 0
        self._restart_after: float | None = None
        self._orphaned_recorders: list[object] = []
        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()

        self.launching = False
        self._launch_started: float | None = None
        self._last_launch: float | None = None
        self.last_transcript = ""
        self.last_decision = ""
        self.last_action = ""
        self.last_error = ""
        #: Explicit microphone ownership lifecycle state.
        self._state: WakeListenerState = WakeListenerState.WAKE_LISTENING
        self._state_entry_at: float | None = self._monotonic()
        self._alan_pid: int | None = None
        self._alan_creation_time: str | None = None

    @property
    def transcript_queue(self) -> "queue.Queue[str]":
        return self._queue

    def status(self) -> dict:
        """Credential-safe state for diagnostics."""
        with self._state_lock:
            return {
                "state": self._state.value,
                "state_entry_at": self._state_entry_at,
                "running": self._recorder is not None and self._recorder.poll() is None,
                "alan_running": bool(self._alan_running()),
                "launching": self.launching,
                "last_transcript": self.last_transcript,
                "last_decision": self.last_decision,
                "last_action": self.last_action,
                "last_error": self.last_error,
            }

    def _record(self, *, transcript: str = "", decision: str = "",
                action: str = "", error: object = "") -> None:
        with self._state_lock:
            if transcript:
                self.last_transcript = _safe_text(transcript)
            if decision:
                self.last_decision = decision
            if action:
                self.last_action = action
            if error:
                self.last_error = _safe_text(error)

    def _start_recorder(self) -> bool:
        """Own one continuous recorder session while Alan is closed."""
        with self._state_lock:
            if self._recorder is not None and self._recorder.poll() is None:
                return True
            if not getattr(self.settings, "enabled", True):
                self._record(action="voice-disabled", error="voice input is disabled")
                return False
            if not getattr(self.settings, "hands_free_enabled", False):
                self._record(
                    action="hands-free-disabled",
                    error="hands-free wake is not enabled",
                )
                return False
            if self._orphans_active():
                self._record(
                    action="recorder-orphaned",
                    error="a previous wake recorder still owns the microphone",
                )
                return False

            ok, note = ensure_voice_sidecar(
                self.settings,
                timeout=self.config.sidecar_wait_seconds,
                process_factory=self._process_factory,
                sleep=self._sleep,
                monotonic=self._monotonic,
                voice_ready_fn=self._voice_ready,
            )
            if not ok:
                self._record(action="sidecar-unavailable", error=note)
                logger.warning("[wake] recorder not started: %s", note)
                return False

            control_path = self._control_path_factory()
            command = self._command_builder(
                self.settings, control_path=control_path, continuous=True
            )
            env = os.environ.copy()
            if getattr(self.settings, "api_key", ""):
                env["WF_API_KEY"] = self.settings.api_key
            try:
                process = self._recorder_factory(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:
                self._record(action="recorder-failed", error=exc)
                logger.error("[wake] recorder start failed: %s: %s", type(exc).__name__, exc)
                return False

            self._recorder = process
            self._control_path = control_path
            self._spawned_at = self._monotonic()
            self._restart_after = None
            self._pump_threads = [
                threading.Thread(
                    target=self._pump_stdout, args=(process,), daemon=True,
                    name="wake-transcripts",
                ),
                threading.Thread(
                    target=self._pump_stderr, args=(process,), daemon=True,
                    name="wake-diagnostics",
                ),
            ]
            for thread in self._pump_threads:
                thread.start()
            logger.info("[wake] listening pid=%s", getattr(process, "pid", "?"))
            return True

    def _stop_recorder(self) -> None:
        """Release the microphone before Alan's own recorder can open it."""
        with self._state_lock:
            process = self._recorder
            control_path = self._control_path
            if process is None:
                return
            try:
                if control_path and not self._write_control(control_path, "stop"):
                    logger.warning("[wake] recorder stop request was not written")
            except Exception as exc:
                logger.warning("[wake] recorder stop request failed: %s", exc)
            self._wait_for_recorder_exit(process)
            for thread in self._pump_threads:
                thread.join(timeout=0.5)
            self._recorder = None
            self._control_path = ""
            self._spawned_at = None
            self._pump_threads = []

    def _wait_for_recorder_exit(self, process) -> None:
        """Escalate stop -> terminate -> kill so the device is really released."""
        try:
            if process.poll() is not None:
                return
        except Exception:
            return
        try:
            process.wait(timeout=self.config.stop_wait_seconds)
            return
        except subprocess.TimeoutExpired:
            logger.warning("[wake] recorder did not exit; terminating it")
        except Exception as exc:
            logger.warning("[wake] recorder wait failed: %s", exc)
            return
        try:
            process.terminate()
        except Exception as exc:
            logger.warning("[wake] recorder terminate failed: %s", exc)
        try:
            process.wait(timeout=1.0)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception as exc:
            logger.warning("[wake] recorder wait after terminate failed: %s", exc)
            return
        try:
            process.kill()
        except Exception as exc:
            logger.warning("[wake] recorder kill failed: %s", exc)
        try:
            process.wait(timeout=1.0)
        except Exception as exc:
            with self._state_lock:
                if process not in self._orphaned_recorders:
                    self._orphaned_recorders.append(process)
            self._record(action="recorder-orphaned", error=exc)
            logger.error("[wake] recorder still holds the microphone after kill")

    def _orphans_active(self) -> bool:
        """True while a killed recorder has not actually left the device."""
        remaining: list[object] = []
        for process in self._orphaned_recorders:
            try:
                if process.poll() is not None:
                    continue
            except Exception:
                pass
            try:
                process.kill()
            except Exception:
                pass
            remaining.append(process)
        self._orphaned_recorders = remaining
        return bool(remaining)

    def _recover_exited(self, process) -> None:
        """Replace a recorder that exited on its own, with a bounded budget."""
        spawned_at = self._spawned_at
        if spawned_at is not None and (
            self._monotonic() - spawned_at >= self.config.stable_run_seconds
        ):
            # A recorder that survived a real listening session earns a clean
            # failure budget; immediate exits must accumulate.
            self._restart_attempts = 0
        self._stop_recorder()
        if self._restart_attempts >= self.config.max_restarts:
            self._restart_after = None
            self._record(
                action="recorder-gave-up",
                error="recorder exited repeatedly while Alan was closed",
            )
            logger.error("[wake] recorder failed repeatedly; pausing wake listener")
            self._stop_event.set()
            return
        self._restart_attempts += 1
        delay = self.config.restart_delay * (2 ** (self._restart_attempts - 1))
        self._restart_after = (
            self._monotonic() + delay if delay > 0.0 else None
        )
        self._record(action="recorder-recovered")
        logger.warning("[wake] recorder exited; restarting in %.1fs", delay)

    def _pump_stdout(self, process) -> None:
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        try:
            for line in stream:
                payload = parse_transcript_line(line)
                if payload is None:
                    continue
                text = str(payload.get("text") or "").strip()
                if text:
                    self._queue.put(text)
                    logger.info("[wake] transcript: %s", _safe_text(text))
        except Exception:
            logger.exception("[wake] transcript stream failed")

    def _pump_stderr(self, process) -> None:
        stream = getattr(process, "stderr", None)
        if stream is None:
            return
        try:
            for line in stream:
                message = line.strip()
                if message:
                    logger.warning("[wake] recorder: %s", _safe_text(message))
        except Exception:
            logger.exception("[wake] diagnostics stream failed")

    def _drain_transcripts(self) -> list[str]:
        texts: list[str] = []
        while True:
            try:
                texts.append(self._queue.get_nowait())
            except queue.Empty:
                return texts

    def _cooldown_active(self) -> bool:
        if self._last_launch is None:
            return False
        return (
            self._monotonic() - self._last_launch
            < self.config.launch_cooldown_seconds
        )

    def _set_state(self, state: WakeListenerState) -> None:
        """Transition to a new lifecycle state and record the entry time."""
        with self._state_lock:
            if self._state != state:
                self._state = state
                self._state_entry_at = self._monotonic()
                logger.info(
                    "[wake] state=%s pid=%s", state.value, os.getpid()
                )

    def tick(self) -> None:
        """Perform one observation/decision cycle."""
        # ---- Alan-active path: no mic ownership, just monitor --------------
        if self._alan_running():
            self._set_state(WakeListenerState.ALAN_ACTIVE)
            # Anything queued here predates the handoff to Alan's recorder.
            # Drop it so a late final cannot relaunch Alan after a manual close.
            self._drain_transcripts()
            if self._recorder is not None:
                self._set_state(WakeListenerState.RELEASING_MICROPHONE)
                self._stop_recorder()
            if self.launching:
                self.launching = False
                self._launch_started = None
            self._record(decision="alan-running", action="microphone-released")
            return

        # ---- Launch-in-progress path: no new wake events ------------------
        if self.launching:
            self._set_state(WakeListenerState.LAUNCHING_ALAN)
            # Duplicates while launching belong to the same utterance.
            self._drain_transcripts()
            started = self._launch_started
            if started is not None and (
                self._monotonic() - started > self.config.launch_timeout_seconds
            ):
                self.launching = False
                self._launch_started = None
                self._set_state(WakeListenerState.WAKE_LISTENING)
                self._record(action="launch-wait-expired")
            elif self._alan_running():
                self.launching = False
                self._launch_started = None
                self._set_state(WakeListenerState.RELEASING_MICROPHONE)
                self._stop_recorder()
                self._record(decision="alan-running", action="microphone-released")
            else:
                self._record(decision="cooldown")
            return

        # ---- Recorder backoff path ---------------------------------------
        if self._restart_after is not None:
            self._set_state(WakeListenerState.RECOVERING)
            if self._monotonic() < self._restart_after:
                self._drain_transcripts()
                self._record(decision="recorder-backoff")
                return
            self._restart_after = None
            self._set_state(WakeListenerState.REACQUIRING_MICROPHONE)

        # ---- Ensure one recorder is running --------------------------------
        if self._recorder is None:
            if self._alan_running():
                self._set_state(WakeListenerState.ALAN_ACTIVE)
                self._record(decision="alan-running", action="microphone-released")
                return
            if not self._start_recorder():
                self._set_state(WakeListenerState.ERROR)
                return
            self._set_state(WakeListenerState.WAKE_LISTENING)
        elif self._recorder.poll() is not None:
            self._recover_exited(self._recorder)
            if self._stop_event.is_set() or self._recorder is None:
                return

        # ---- Process transcripts ------------------------------------------
        for text in self._drain_transcripts():
            self._record(transcript=text)
            if not is_wake_phrase(text):
                self._record(decision="ignore", action="ignored")
                logger.info(
                    "[wake] transcript_received text=%s wake_match=false "
                    "reason=not_a_wake_phrase", _safe_text(text)
                )
                continue
            logger.info(
                "[wake] transcript_received text=%s wake_match=true", _safe_text(text)
            )
            if self._cooldown_active():
                self._record(decision="cooldown", action="ignored")
                logger.info(
                    "[wake] wake_decision=rejected reason=cooldown "
                    "text=%s", _safe_text(text)
                )
                continue
            if self._alan_running():
                self._set_state(WakeListenerState.ALAN_ACTIVE)
                self._record(decision="alan-running", action="ignored")
                self._stop_recorder()
                logger.info(
                    "[wake] wake_decision=rejected reason=alan_already_running "
                    "text=%s", _safe_text(text)
                )
                continue

            # ---- Wake phrase accepted: single launch transaction -----------
            self._set_state(WakeListenerState.WAKE_MATCHED)
            self._record(decision="wake")
            logger.info(
                "[wake] decision=wake action=launch transcript=%s", _safe_text(text)
            )
            # Release the mic before the launcher starts Alan's recorder.
            self._set_state(WakeListenerState.RELEASING_MICROPHONE)
            self._stop_recorder()
            try:
                ok = bool(self._launch_alan())
            except Exception as exc:
                ok = False
                self._record(error=exc)
                logger.exception("[wake] launcher failed")
            self._record(action="launched" if ok else "launch-failed")
            self.launching = True
            self._launch_started = self._monotonic()
            self._last_launch = self._launch_started
            # Do not let a second final from this utterance survive the cooldown.
            self._drain_transcripts()
            self._set_state(WakeListenerState.LAUNCHING_ALAN)
            break

    def _startup_grace_active(self, deadline: float) -> bool:
        """Defer the first mic open while the logon desktop launch is in flight."""
        return self._monotonic() < deadline and not self._alan_running()

    def run(self) -> None:
        """Run until :meth:`stop` is called."""
        logger.info("[wake] listener started (pid=%s)", os.getpid())
        grace_until = self._monotonic() + self.config.startup_grace_seconds
        while not self._stop_event.is_set():
            try:
                if self._startup_grace_active(grace_until):
                    self._record(decision="startup-grace")
                    self._sleep(
                        min(self.config.poll_interval, max(
                            0.0, grace_until - self._monotonic()
                        ))
                    )
                    continue
                self.tick()
            except Exception as exc:
                self._record(error=exc)
                logger.exception("[wake] listener tick failed")
            self._sleep(self.config.poll_interval)
        self._set_state(WakeListenerState.STOPPING)
        self._stop_recorder()
        logger.info("[wake] listener stopped")

    def stop(self) -> None:
        self._set_state(WakeListenerState.STOPPING)
        self._stop_event.set()
        self._stop_recorder()
        _release_single_instance_lock()


_lock_handle = None
_lock_mutex = None


def _release_single_instance_lock(
    mutex_name: str = "Global\\AlanWakeListenerMutex",
) -> None:
    """Release the held named-mutex lock and close its handle."""
    global _lock_mutex
    if _lock_mutex is None:
        return
    import ctypes
    handle = ctypes.c_void_p(_lock_mutex)
    try:
        ctypes.windll.kernel32.ReleaseMutex(handle)
    except Exception:
        pass
    try:
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass
    _lock_mutex = None


def acquire_single_instance_lock(
    path: Path | None = None,
    mutex_name: str = "Global\\AlanWakeListenerMutex",
) -> bool:
    """Return False when another wake listener already holds the lock.

    Uses a Windows named mutex with the Global namespace prefix so the
    lock is machine-wide and contended across every Python interpreter
    (.venv, system Python, pythonw, etc.), not just within one process.
    The mutex name is a proper wide string (not bytes) so that
    CreateMutexW resolves the same object for every caller.
    """
    global _lock_handle
    global _lock_mutex
    path = Path(path or (ROOT / "data" / "alan-wake-listener.lock"))
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,  # lpMutexAttributes
            ctypes.c_bool,    # bInitialOwner
            ctypes.c_wchar_p, # lpName
        ]
        kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        # Global\ namespace makes the mutex machine-wide; the Python str
        # (not bytes) is marshalled as UTF-16 by CreateMutexW so every
        # interpreter sees the same named object.
        handle = kernel32.CreateMutexW(None, True, mutex_name)
        if handle:
            last_error = ctypes.GetLastError()
            if last_error == 0:
                _lock_mutex = int(handle)
                return True
            if last_error == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                return False
            kernel32.CloseHandle(handle)
            return False
        return False
    else:
        # Fallback to file locking on non-Windows
        handle = path.open("a+", encoding="utf-8")
        try:
            handle.seek(0)
            handle.write("\0")
            handle.flush()
            handle.seek(0)
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        _lock_handle = handle
        return True
