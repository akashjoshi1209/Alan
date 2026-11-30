"""Standalone wake phrase listener for starting Alan while he is closed.

This process runs at logon, independently of the desktop app. When hands-free
wake is enabled, it owns the microphone only while Alan Desktop is not running;
as soon as Alan is up, the recorder is released so the in-app hands-free mode
can own the device instead.
A fresh ``Alan, wake up`` is the only event that launches the desktop app. There
is no watchdog and no automatic relaunch after the user closes Alan.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass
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


def _safe_text(value: object) -> str:
    """Short, credential-safe preview for logs and status fields."""
    text = str(value or "").replace("\n", " ").replace("\r", " ")
    return _SECRET_RE.sub("***", text)[:200]


def is_wake_phrase(text: str) -> bool:
    """True when a transcript contains the wake phrase."""
    return bool(_WAKE_RE.search((text or "").strip()))


def alan_is_running(url: str = "http://127.0.0.1:8767/api/status") -> bool:
    """True while the Alan desktop HTTP service answers on loopback."""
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
        self._alan_running = alan_running or alan_is_running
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

    @property
    def transcript_queue(self) -> "queue.Queue[str]":
        return self._queue

    def status(self) -> dict:
        """Credential-safe state for diagnostics."""
        with self._state_lock:
            return {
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

    def tick(self) -> None:
        """Perform one observation/decision cycle."""
        if self._alan_running():
            # Anything queued here predates the handoff to Alan's own recorder.
            # Keeping it would let a late final relaunch him after a manual
            # close, so drop it when the microphone is released.
            self._drain_transcripts()
            if self._recorder is not None:
                self._stop_recorder()
            if self.launching:
                self.launching = False
                self._launch_started = None
            self._record(decision="alan-running", action="microphone-released")
            return

        if self.launching:
            # Duplicates arriving while the launcher is in flight belong to
            # the same utterance, not to a new spoken request.
            self._drain_transcripts()
            started = self._launch_started
            if started is not None and (
                self._monotonic() - started > self.config.launch_timeout_seconds
            ):
                self.launching = False
                self._launch_started = None
                self._record(action="launch-wait-expired")
            else:
                self._record(decision="cooldown")
            return

        if self._restart_after is not None:
            if self._monotonic() < self._restart_after:
                self._drain_transcripts()
                self._record(decision="recorder-backoff")
                return
            self._restart_after = None

        if self._recorder is None:
            if not self._start_recorder():
                return
        elif self._recorder.poll() is not None:
            self._recover_exited(self._recorder)
            if self._stop_event.is_set() or self._recorder is None:
                return

        for text in self._drain_transcripts():
            self._record(transcript=text)
            if not is_wake_phrase(text):
                self._record(decision="ignore", action="ignored")
                continue
            if self._cooldown_active():
                self._record(decision="cooldown", action="ignored")
                continue
            if self._alan_running():
                self._record(decision="alan-running", action="ignored")
                self._stop_recorder()
                continue

            self._record(decision="wake")
            logger.info(
                "[wake] decision=wake action=launch transcript=%s", _safe_text(text)
            )
            # Release the mic before the launcher can start Alan's recorder.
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
        self._stop_recorder()
        logger.info("[wake] listener stopped")

    def stop(self) -> None:
        self._stop_event.set()
        self._stop_recorder()


_lock_handle = None


def acquire_single_instance_lock(path: Path | None = None) -> bool:
    """Return False when another wake listener already holds the lock."""
    global _lock_handle
    path = Path(path or (ROOT / "data" / "alan-wake-listener.lock"))
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        handle.seek(0)
        handle.write("\0")
        handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover - Windows is the shipping target
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle
    return True
