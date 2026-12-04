"""Neon web UI window for Alan Desktop."""
from __future__ import annotations

import ctypes
import logging
import os
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMainWindow, QSystemTrayIcon, QMenu
from PySide6.QtWebEngineWidgets import QWebEngineView

from alan.assistant import Alan
from alan.audio_coordinator import AudioCoordinator
from alan.audio_engine import AudioEngine, PLAYBACK_SAMPLE_RATE, SessionMode
from alan.config import HOME, LOG_DIR, load_settings
from alan.core.events import Events
from alan.voice import tts_ready
from .approvals import ApprovalBridge
from .neon_server import start_server, _alan_lock
from .neon_speech import NeonSpeechOutput

logger = logging.getLogger("alan.desktop")

#: A hands-free recorder must not attach to a sidecar that is about to be
#: replaced. The launcher script prints ``whisper sidecar ready`` only after
#: the new listener owns port 8181; wait for that line before opening the mic.
SIDECAR_READY_TIMEOUT = 35.0
SIDECAR_READY_POLL = 0.25


def _desktop_services_external() -> bool:
    """True when the unified launcher owns the audio/TTS sidecars.

    The launcher sets this before starting run_desktop_neon.py.  In that mode
    Alan must not start (or stop) the services itself: doing so would create a
    duplicate Audio I/O sidecar or kill one that the launcher still supervises.
    """
    return os.environ.get("ALAN_DESKTOP_SERVICES_EXTERNAL", "").strip() == "1"


def _always_on_mode() -> bool:
    """True when launched by the watchdog; closing the window only hides it."""
    value = os.environ.get("ALAN_ALWAYS_ON", "").strip().lower()
    return value in {"1", "true", "yes"}


class AlanNeonWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Alan")
        self.setMinimumSize(1024, 640)
        self.resize(1648, 928)

        icon_path = Path(__file__).parent / "resources" / "alan.ico"
        if not icon_path.exists():
            icon_path = Path(__file__).parent / "resources" / "alan.png"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.alan = None
        self.httpd = None
        self.port = 8767
        self._tts_proc = None
        self._tts_job = None
        self._tts_log = None
        self._tts_ready_ok = False
        self._tts_ready_note = "TTS readiness not checked"
        self._voice_proc = None
        self._voice_job = None
        self._voice_log = None
        self._audio_proc = None
        self._audio_job = None
        self._startup_failed = False
        self._always_on = _always_on_mode()
        self._quit_from_tray = False
        #: Structured shutdown diagnostics.
        self._shutdown_reason: str | None = None
        self._shutdown_initiated_at: float | None = None
        self._shutdown_initiator: str | None = None
        self._shutdown_cleanup_done = False

        self.view = QWebEngineView()
        self.setCentralWidget(self.view)

        self._log_startup_identity()

        try:
            self.init_alan()
            if self._startup_failed or self.alan is None:
                # Alan construction failed critically; do not present a
                # partially initialized desktop as ready.
                return
            logger.info("AlanNeonWindow: starting local HTTP server")
            self.httpd, self.port = self._start_http_server()
            self.view.load(QUrl(f"http://127.0.0.1:{self.port}/"))
        except Exception as exc:  # noqa: BLE001 - report startup failure
            logger.exception("Alan desktop window initialization failed")
            self._startup_failed = True
            self._show_startup_error(exc)
            return

        if _desktop_services_external():
            logger.info(
                "[audio] services are managed by the desktop launcher; "
                "skipping built-in TTS/audio sidecar startup"
            )
        else:
            # Start the TTS sidecar so Alan can speak his replies aloud.
            self._start_tts_sidecar()

            # Start the audio sidecar so Alan can own physical audio devices.
            self._start_audio_sidecar()

        # System tray + notifications
        self.tray = QSystemTrayIcon(self)
        icon_path = Path(__file__).parent / "resources" / "alan.png"
        if icon_path.exists():
            self.tray.setIcon(QIcon(str(icon_path)))
        self.tray.setToolTip("Alan")
        menu = QMenu()
        show_act = menu.addAction("Show")
        show_act.triggered.connect(self.show)
        quit_label = "Quit Alan" if self._always_on else "Quit"
        quit_act = menu.addAction(quit_label)
        quit_act.triggered.connect(self.quit_from_tray)
        self.tray.setContextMenu(menu)
        self.tray.show()

        def notify(title, message):
            try:
                self.tray.showMessage(title, message, QSystemTrayIcon.Information, 5000)
            except Exception:
                pass

        import alan.desktop.neon_server as ns
        ns.NOTIFY_CALLBACK = notify

        # Subscribe to scheduler events
        if self.alan is not None:
            try:
                bus = self.alan.runtime.bus
                def on_finished(event):
                    try:
                        fields = getattr(event, "fields", {}) or {}
                        task_id = fields.get("task_id", "")
                        summary = fields.get("summary", "")
                        ok = fields.get("ok", True)
                        title = "Alan - Task complete" if ok else "Alan - Task failed"
                        msg = f"{task_id}: {summary}" if summary else f"Task {task_id} finished."
                        notify(title, msg)
                    except Exception:
                        pass
                bus.subscribe("task.finished", on_finished)
                bus.subscribe("task.failed", on_finished)
            except Exception:
                pass
            try:
                self.alan.start_scheduler()
            except Exception:
                pass
            try:
                self.alan.start_telegram()
            except Exception:
                pass

        # Hands-free starts on the first real show, not during construction:
        # headless tests and startup-failure paths must not open a microphone.
        self._hands_free_started = False
        #: Foreground activation attempted once per window lifetime.
        self._foreground_activated = False

    def showEvent(self, event):
        super().showEvent(event)
        # Restore from minimized and bring to the front.  This matters
        # especially when Alan is launched by the wake listener: the user
        # may be in another application and needs the window to appear.
        if not self._foreground_activated:
            self._foreground_activated = True
            try:
                self.showNormal()
                self.raise_()
                self.activateWindow()
                # Safe Win32 foreground activation.  Windows may deny
                # focus-stealing if the calling process is not in the
                # foreground; that is expected and handled below.
                hwnd = int(self.winId())
                if hwnd:
                    result = ctypes.windll.user32.SetForegroundWindow(hwnd)
                    if result:
                        logger.info(
                            "[wake] foreground activation succeeded pid=%s hwnd=%s",
                            os.getpid(), hwnd,
                        )
                    else:
                        # Fallback: flash the taskbar button so the user
                        # notices Alan is ready even without focus theft.
                        self._flash_taskbar(hwnd)
                        logger.warning(
                            "[wake] foreground activation denied; taskbar "
                            "flash used pid=%s hwnd=%s", os.getpid(), hwnd,
                        )
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("[wake] foreground activation failed: %s", exc)
        if not self._hands_free_started:
            self._hands_free_started = True
            self._start_hands_free()

    def _flash_taskbar(self, hwnd: int) -> None:
        """Flash the taskbar button as a non-intrusive attention indicator.

        Used when SetForegroundWindow is denied by Windows focus-stealing
        restrictions.  Flashes 3 times with a short pause between flashes.
        """
        try:
            FLASHW_TRAY = 0x00000002
            FLASHW_TIMER = 0x00000004
            FLASHW_TRAY_AND_TIMER = FLASHW_TRAY | FLASHW_TIMER
            FLASHW_STOP = 0x00000000

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_uint),
                    ("hwnd", ctypes.c_void_p),
                    ("dwFlags", ctypes.c_uint),
                    ("uCount", ctypes.c_uint),
                    ("dwTimeout", ctypes.c_uint),
                ]

            fwi = FLASHWINFO(
                cbSize=ctypes.sizeof(FLASHWINFO),
                hwnd=hwnd,
                dwFlags=FLASHW_TRAY_AND_TIMER,
                uCount=3,
                dwTimeout=0,
            )
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(fwi))
        except Exception:  # pragma: no cover - best effort
            logger.exception("[wake] taskbar flash failed")

    def _log_startup_identity(self):
        """Record process identity for diagnostic reconstruction."""
        import platform
        try:
            parent = os.getppid()
        except Exception:
            parent = None
        logger.info(
            "AlanNeonWindow starting: pid=%s ppid=%s exe=%s python=%s script=%s",
            os.getpid(), parent, sys.executable, platform.python_version(),
            os.path.abspath(sys.argv[0] if sys.argv else __file__),
        )

    def _start_http_server(self):
        """Start the HTTP server, surfacing bind failures clearly.

        Returns (httpd, port). Raises on failure so __init__ can present
        a visible error and stop startup cleanly.
        """
        import alan.desktop.neon_server as ns
        try:
            httpd, port = start_server(self.alan, self.port)
            logger.info("HTTP server listening on 127.0.0.1:%s", port)
            return httpd, port
        except OSError as exc:
            logger.error("HTTP server bind failed on port %s: %s", self.port, exc)
            raise
        except Exception as exc:  # noqa: BLE001 - surface all server failures
            logger.error("HTTP server startup failed: %s", exc)
            raise

    def _show_startup_error(self, exc):
        """Display a clear desktop error dialog for startup failure."""
        try:
            from PySide6.QtWidgets import QMessageBox
            msg = QMessageBox(self)
            msg.setIcon(QMessageBox.Critical)
            msg.setWindowTitle("Alan - Startup Failed")
            msg.setText("Alan could not start.")
            msg.setDetailedText(f"{type(exc).__name__}: {exc}")
            msg.exec()
        except Exception:  # pragma: no cover - Qt may not be usable
            logger.error("Could not show startup error dialog: %s", exc)

    def init_alan(self):
        # Chat runs in the HTTP server's worker threads, so the confirmer must
        # also be thread-safe: ApprovalBridge blocks the worker while this
        # Qt window's web UI shows the request and answers Approve/Reject.
        # A Qt dialog raised from a server thread is not safe, which is why
        # the old neon desktop could not ask at all.
        self.approvals = ApprovalBridge()
        import alan.desktop.neon_server as ns
        ns.APPROVAL_BRIDGE = self.approvals
        try:
            self.alan = Alan(
                confirmer=self.approvals.confirm,
                attach_trace=True,
                trace_name="desktop-events.jsonl",
            )
            logger.info("Alan runtime initialized")
        except Exception as e:
            logger.exception("Failed to initialize Alan: %s", e)
            self._startup_failed = True
            self._show_startup_error(e)
            # Do not continue with self.alan = None -- a degraded desktop
            # pretending to be ready is worse than a clear failure.
            return
        # Create the audio coordinator and shared audio engine first.  Neon's
        # speech adapter needs both at construction time so it can own the
        # physical playback session instead of only the logical coordinator.
        logger.info("init_alan: initializing audio coordinator and engine")
        self.audio_coordinator = AudioCoordinator()
        self.audio_engine = AudioEngine(
            coordinator=self.audio_coordinator,
            playback_sample_rate=PLAYBACK_SAMPLE_RATE,
        )
        # The sidecar is optional and best-effort.  A missing, slow or broken
        # sidecar must never prevent the HTTP server from binding and the
        # window from appearing (the original startup regression).  Report the
        # traceback, then continue in a degraded no-audio mode.
        logger.info("init_alan: starting audio engine (best-effort)")
        try:
            self.audio_engine.start(mode=SessionMode.EXCLUSIVE)
        except Exception as exc:  # noqa: BLE001 - optional subsystem
            logger.exception(
                "audio engine start failed; continuing without audio sidecar: %s",
                exc,
            )
        logger.info("init_alan: audio phase complete")

        # Initialize Neon speech output and wire it to the neon server handler.
        # The adapter is a SpeechOutput subclass, so existing callers and tests
        # that check the interface continue to work unchanged.
        logger.info("init_alan: initializing Neon speech output")
        self.speech_output = NeonSpeechOutput(
            load_settings().voice,
            coordinator=self.audio_coordinator,
            engine=self.audio_engine,
        )
        import alan.desktop.neon_server as ns
        ns.speech_output = self.speech_output
        ns.NeonHandler.speech_output = self.speech_output
        ns.audio_coordinator = self.audio_coordinator
        ns.NeonHandler.audio_coordinator = self.audio_coordinator
        ns.audio_engine = self.audio_engine
        # Expose the window so the listen endpoint can lazily start the
        # whisper sidecar on first mic use (keeps the machine cool when idle).
        ns.voice_sidecar = self
        ns.NeonHandler.voice_sidecar = self

        # Door greetings are autonomous: the watcher owns its own snapshot
        # source (Samsung only) and speaks through Neon's shared audio session.
        # A missing or disabled watcher must never block desktop startup.
        try:
            door_watch = getattr(self.alan.runtime, "door_watch", None)
            if door_watch is not None:
                door_watch.set_speaker(self.speech_output.speak)
                door_watch.start()
                logger.info("Samsung door watch started")
            else:
                logger.info("Door watch unavailable; continuing without it")
        except Exception as exc:  # noqa: BLE001 - optional subsystem
            logger.exception("Door watch start failed: %s", exc)

    def _start_tts_sidecar(self):
        """Start the TTS sidecar so Alan can speak his replies aloud.

        Launches the PowerShell wrapper under a Windows Job Object so that
        all descendant processes (including the Python Piper server) are
        terminated when the job is closed, even if the parent exits
        ungracefully.
        """
        script = HOME / "scripts" / "tts-serve.ps1"
        if not script.is_file():
            logger.info("[TTS] sidecar script not found: %s", script)
            return
        exe = HOME / "env" / "tts" / "python" / "python.exe"
        if not exe.is_file():
            logger.info("[TTS] python interpreter not found: %s", exe)
            return

        # Prevent duplicate sidecar launches.
        if self._tts_proc is not None:
            logger.info("[TTS] sidecar already running (pid=%s)", self._tts_proc.pid)
            return

        job = None
        try:
            kernel32 = ctypes.windll.kernel32
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

            # Create a job object that kills all processes when the last handle
            # to it is closed.
            job = kernel32.CreateJobObjectW(None, None)
            if job:
                # JOBOBJECT_BASIC_LIMIT_INFORMATION: LimitFlags at offset 16.
                buf = ctypes.create_string_buffer(48)
                ctypes.memmove(
                    ctypes.addressof(buf) + 16,
                    struct.pack("<I", JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
                    4,
                )
                kernel32.SetInformationJobObject(
                    job, 6, buf, ctypes.sizeof(buf)
                )

            creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

            # A real log file makes startup failures visible. The old DEVNULL
            # hid model-load errors while speech silently stayed offline.
            log_path = LOG_DIR / "tts-sidecar.log"
            log_handle = None
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_handle.write(f"{stamp} sidecar start\n")
                log_handle.flush()
            except Exception:
                if log_handle is not None:
                    try:
                        log_handle.close()
                    except Exception:
                        pass
                log_handle = None
            self._tts_log = log_handle
            log_target = log_handle if log_handle is not None else subprocess.DEVNULL

            self._tts_proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(script)],
                stdout=log_target,
                stderr=log_target,
                stdin=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            # Associate the process with the job object.
            if job:
                kernel32.AssignProcessToJobObject(job, self._tts_proc.pid)
                self._tts_job = job
            else:
                self._tts_job = None

            logger.info(
                "[TTS] sidecar started (pid=%s, job=%s, log=%s)",
                self._tts_proc.pid, bool(job), log_path,
            )
            # Do not block the window on model load. A bounded background
            # probe makes readiness real and observable instead of assuming
            # "process started" means "audio available".
            threading.Thread(
                target=self._poll_tts_ready,
                name="neon-tts-ready",
                daemon=True,
            ).start()
        except Exception as exc:
            logger.exception("[TTS] failed to start sidecar: %s", exc)
            self._tts_proc = None
            self._tts_job = None
            if self._tts_log is not None:
                try:
                    self._tts_log.close()
                except Exception:
                    pass
                self._tts_log = None
            self._tts_ready_ok = False
            self._tts_ready_note = f"TTS sidecar failed to start: {exc}"
            if job is not None:
                try:
                    ctypes.windll.kernel32.CloseHandle(job)
                except Exception:
                    pass

    def _poll_tts_ready(self):
        """Bounded background readiness probe for the TTS sidecar.

        Starting the process only proves that the launcher ran; the model may
        still be loading or may have failed. This records what /ready actually
        said so the UI can show a degraded voice state instead of silence.
        """
        deadline = time.monotonic() + 30.0
        note = "TTS sidecar did not become ready within 30s"
        ok = False
        try:
            settings = load_settings().voice
            while time.monotonic() < deadline:
                ok, note = tts_ready(settings)
                if ok or self._startup_failed:
                    break
                time.sleep(1.0)
        except Exception as exc:  # pragma: no cover - diagnostic only
            note = f"TTS readiness probe failed: {exc}"
            ok = False
        self._tts_ready_ok = bool(ok)
        self._tts_ready_note = str(note)
        if ok:
            logger.info("[TTS] ready probe: %s", note)
        else:
            logger.warning("[TTS] degraded: %s", note)

    def _start_audio_sidecar(self) -> bool:
        """Start the dedicated Audio I/O sidecar so Alan can own physical audio devices.

        The sidecar runs under env\\audio\\python and owns the microphone and
        speaker via PyAudio.  It serves a loopback WebSocket on port 8183 for
        control and PCM transport from the main process.  Mirrors
        _start_tts_sidecar.  Returns True when the sidecar was started (or is
        already up).
        """
        script = HOME / "scripts" / "audio-serve.ps1"
        if not script.is_file():
            logger.info("[audio] sidecar script not found: %s", script)
            return False
        exe = HOME / "env" / "audio" / "python" / "python.exe"
        if not exe.is_file():
            logger.info("[audio] python interpreter not found: %s", exe)
            return False

        if self._audio_proc is not None:
            logger.info("[audio] sidecar already running (pid=%s)", self._audio_proc.pid)
            return True

        job = None
        try:
            kernel32 = ctypes.windll.kernel32
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

            job = kernel32.CreateJobObjectW(None, None)
            if job:
                buf = ctypes.create_string_buffer(48)
                ctypes.memmove(
                    ctypes.addressof(buf) + 16,
                    struct.pack("<I", JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
                    4,
                )
                kernel32.SetInformationJobObject(
                    job, 6, buf, ctypes.sizeof(buf)
                )

            command = [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script),
            ]
            creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

            # A log file makes sidecar failures visible.
            log_path = HOME / "data" / "logs" / "audio-sidecar.log"
            log_handle = None
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_handle.write(f"{stamp} sidecar start\n")
                log_handle.flush()
            except Exception:
                if log_handle is not None:
                    try:
                        log_handle.close()
                    except Exception:
                        pass
                log_handle = None
            self._audio_log = log_handle
            log_target = log_handle if log_handle is not None else subprocess.DEVNULL

            self._audio_proc = subprocess.Popen(
                command,
                stdout=log_target,
                stderr=log_target,
                stdin=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            if job:
                kernel32.AssignProcessToJobObject(job, self._audio_proc.pid)
                self._audio_job = job

            logger.info(
                "[audio] sidecar started (pid=%s, job=%s)",
                self._audio_proc.pid, bool(job),
            )
            return True
        except Exception as exc:
            logger.exception("[audio] failed to start sidecar: %s", exc)
            self._audio_proc = None
            self._audio_job = None
            if self._audio_log is not None:
                try:
                    self._audio_log.close()
                except Exception:
                    pass
                self._audio_log = None
            if job is not None:
                try:
                    ctypes.windll.kernel32.CloseHandle(job)
                except Exception:
                    pass
            return False

    def _stop_audio_sidecar(self):
        """Stop the audio sidecar started by _start_audio_sidecar. Idempotent."""
        job = getattr(self, "_audio_job", None)

        if job is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(job)
            except Exception:
                pass
            self._audio_job = None

        proc = self._audio_proc
        if proc is None:
            return

        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        self._audio_proc = None
        if self._audio_log is not None:
            try:
                self._audio_log.close()
            except Exception:
                pass
            self._audio_log = None
        logger.info("[audio] sidecar stopped")

    def _stop_tts_sidecar(self):
        """Stop the TTS sidecar started by _start_tts_sidecar.

        Closes the Windows Job Object (killing all descendant processes,
        including the Python Piper child spawned by the PowerShell wrapper)
        and falls back to terminating the wrapper process directly.
        Idempotent: safe to call multiple times.
        """
        job = getattr(self, "_tts_job", None)

        # Close the job object first: this kills all processes in the job,
        # including the Python Piper child that the PowerShell wrapper spawns.
        if job is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(job)
            except Exception:
                pass
            self._tts_job = None

        proc = self._tts_proc
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except Exception:
                        proc.kill()
            except Exception:
                pass
            self._tts_proc = None
        if self._tts_log is not None:
            try:
                self._tts_log.close()
            except Exception:
                pass
            self._tts_log = None
        self._tts_ready_ok = False
        self._tts_ready_note = "TTS sidecar stopped"
        logger.info("[TTS] sidecar stopped")

    def start_voice_sidecar(self) -> bool:
        """Start the whisper-flow STT sidecar so Alan can hear you.

        Lazily launched on first mic use (not at desktop startup) so nothing
        audio-related runs while you're typing. Mirrors _start_tts_sidecar.
        Returns True when the sidecar process was started (or is already up).
        """
        script = HOME / "scripts" / "whisper-serve.ps1"
        if not script.is_file():
            logger.info("[voice] sidecar script not found: %s", script)
            return False
        exe = HOME / "env" / "whisper" / "python" / "python.exe"
        if not exe.is_file():
            logger.info("[voice] python interpreter not found: %s", exe)
            return False

        if self._voice_proc is not None:
            logger.info("[voice] sidecar already running (pid=%s)", self._voice_proc.pid)
            return True

        job = None
        try:
            kernel32 = ctypes.windll.kernel32
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

            job = kernel32.CreateJobObjectW(None, None)
            if job:
                buf = ctypes.create_string_buffer(48)
                ctypes.memmove(
                    ctypes.addressof(buf) + 16,
                    struct.pack("<I", JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
                    4,
                )
                kernel32.SetInformationJobObject(job, 6, buf, ctypes.sizeof(buf))

            command = [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script),
            ]
            creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

            # A real log file makes every sidecar failure visible. DEVNULL used
            # to hide them all. If the log cannot be opened, degrade to DEVNULL
            # rather than refusing to start the sidecar.
            log_path = HOME / "data" / "logs" / "whisper-sidecar.log"
            log_handle = None
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_handle.write(f"{stamp} sidecar start\n")
                log_handle.flush()
            except Exception:
                if log_handle is not None:
                    try:
                        log_handle.close()
                    except Exception:
                        pass
                log_handle = None
            self._voice_log = log_handle
            self._voice_sidecar_log_path = log_path if log_handle is not None else None
            self._voice_sidecar_log_offset = (
                log_handle.tell() if log_handle is not None else 0
            )
            log_target = log_handle if log_handle is not None else subprocess.DEVNULL

            self._voice_proc = subprocess.Popen(
                command,
                stdout=log_target,
                stderr=log_target,
                stdin=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            if job:
                kernel32.AssignProcessToJobObject(job, self._voice_proc.pid)
                self._voice_job = job
            else:
                self._voice_job = None

            logger.info(
                "[voice] sidecar started (pid=%s, job=%s, log=%s): %s",
                self._voice_proc.pid, bool(job),
                str(log_path) if log_handle is not None else "DEVNULL",
                " ".join(command),
            )
            return True
        except Exception as exc:
            logger.exception("[voice] failed to start sidecar: %s", exc)
            self._voice_proc = None
            self._voice_job = None
            self._voice_sidecar_log_path = None
            self._voice_sidecar_log_offset = 0
            if self._voice_log is not None:
                try:
                    self._voice_log.close()
                except Exception:
                    pass
                self._voice_log = None
            if job is not None:
                try:
                    ctypes.windll.kernel32.CloseHandle(job)
                except Exception:
                    pass
            return False

    def _stop_voice_sidecar(self):
        """Stop the voice sidecar started by start_voice_sidecar. Idempotent."""
        job = getattr(self, "_voice_job", None)

        if job is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(job)
            except Exception:
                pass
            self._voice_job = None

        log = getattr(self, "_voice_log", None)
        if log is not None:
            try:
                log.close()
            except Exception:
                pass
            self._voice_log = None

        proc = self._voice_proc
        if proc is None:
            return

        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        self._voice_proc = None
        self._voice_sidecar_log_path = None
        self._voice_sidecar_log_offset = 0
        logger.info("[voice] sidecar stopped")

    def _wait_for_voice_sidecar_ready(self) -> tuple[bool, str]:
        """Wait for the sidecar instance launched by this desktop.

        ``voice_ready`` alone is not enough at startup: an older sidecar can
        answer while ``whisper-serve.ps1`` is still replacing it. A recorder
        attached to that old listener dies with WinError 10054 when the port
        owner changes, so hands-free must wait for the new script's ready
        marker before it opens the microphone.
        """
        path = getattr(self, "_voice_sidecar_log_path", None)
        offset = int(getattr(self, "_voice_sidecar_log_offset", 0) or 0)
        if not path:
            # No log handle means the launch already degraded to DEVNULL.
            # Fall back to the HTTP readiness check instead of blocking forever.
            return True, "whisper sidecar log unavailable; using /ready only"

        proc = getattr(self, "_voice_proc", None)
        deadline = time.monotonic() + SIDECAR_READY_TIMEOUT
        while time.monotonic() < deadline:
            try:
                with open(path, "rb") as handle:
                    handle.seek(offset)
                    tail = handle.read().decode("utf-8", "replace")
            except OSError:
                tail = ""
            if "whisper sidecar ready" in tail:
                return True, "whisper sidecar ready"
            if proc is not None:
                try:
                    if proc.poll() is not None:
                        return False, "whisper sidecar launcher exited before port 8181 was ready"
                except Exception:
                    pass
            time.sleep(SIDECAR_READY_POLL)
        return False, "timed out waiting for whisper sidecar ready"

    def _start_hands_free(self):
        """Create the manager and start listening once the sidecar is ready."""
        try:
            import alan.desktop.neon_server as ns
            settings = load_settings().voice
            if not settings.hands_free_enabled:
                logger.info("[hands-free] disabled in [voice] settings")
                return False
            if not self.start_voice_sidecar():
                logger.warning("[hands-free] whisper sidecar could not start")
                return False
            if ns.hands_free is None:
                ns.hands_free = ns.create_hands_free_manager(self.alan)
            threading.Thread(
                target=self._start_hands_free_when_ready,
                args=(settings, ns.hands_free),
                name="neon-hands-free-start",
                daemon=True,
            ).start()
            return True
        except Exception:
            logger.exception("[hands-free] startup failed")
            return False

    def _start_hands_free_when_ready(self, settings, manager):
        """Bounded readiness wait: a loading model must not look like failure."""
        from ..voice import ready as voice_ready

        sidecar_ok, sidecar_note = self._wait_for_voice_sidecar_ready()
        if not sidecar_ok:
            logger.warning("[hands-free] not started: %s", sidecar_note)
            return

        deadline = time.monotonic() + 30.0
        ok, note = False, "whisper sidecar readiness not checked"
        while time.monotonic() < deadline:
            try:
                ok, note = voice_ready(settings)
            except Exception as exc:  # pragma: no cover - diagnostic only
                note = f"{type(exc).__name__}: {exc}"
            if ok:
                break
            time.sleep(1.0)
        if not ok:
            logger.warning("[hands-free] not started: %s", note)
            return
        try:
            started, note = manager.start()
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("[hands-free] start failed")
            return
        if started:
            logger.info("[hands-free] %s", note)
        else:
            logger.warning("[hands-free] %s", note)

    def _stop_hands_free(self):
        """Stop continuous listening and release the microphone."""
        try:
            import alan.desktop.neon_server as ns
            if ns.hands_free is not None:
                ns.hands_free.stop()
        except Exception:
            logger.exception("[hands-free] stop failed")

    def quit_from_tray(self):
        """Exit deliberately from the tray, even in always-on mode."""
        self._record_shutdown(reason="USER_TRAY_EXIT", initiator="tray_quit_action")
        self._quit_from_tray = True
        self.close()

    def _record_shutdown(self, reason: str, initiator: str) -> None:
        """Record one structured shutdown event.  Idempotent."""
        if self._shutdown_cleanup_done:
            return
        self._shutdown_cleanup_done = True
        import platform
        try:
            parent = os.getppid()
        except Exception:
            parent = None
        self._shutdown_reason = reason
        self._shutdown_initiator = initiator
        self._shutdown_initiated_at = time.monotonic()
        logger.info(
            "SHUTDOWN reason=%s initiator=%s pid=%s ppid=%s exe=%s python=%s "
            "state_entry=%.3fs",
            reason, initiator, os.getpid(), parent, sys.executable,
            platform.python_version(),
            self._shutdown_initiated_at,
        )

    def closeEvent(self, event):
        if self._always_on and not self._quit_from_tray:
            # The window close button is not a shutdown request in always-on
            # mode. Keep the HTTP server and door watcher alive in the tray.
            self.hide()
            event.ignore()
            return
        if not self._shutdown_cleanup_done:
            self._record_shutdown(
                reason="USER_WINDOW_CLOSE",
                initiator="closeEvent",
            )
        self._stop_hands_free()
        if not _desktop_services_external():
            self._stop_tts_sidecar()
        self._stop_voice_sidecar()
        if not _desktop_services_external():
            self._stop_audio_sidecar()
        # Shut down the audio engine: releases cross-process mutex, closes
        # mic/output streams, and clears all buffers.
        if hasattr(self, "audio_engine") and self.audio_engine is not None:
            try:
                self.audio_engine.shutdown()
            except Exception:
                pass
        with _alan_lock:
            if self.alan:
                try:
                    self.alan.stop_scheduler()
                    self.alan.stop_telegram()
                except Exception:
                    pass
                try:
                    door_watch = getattr(self.alan.runtime, "door_watch", None)
                    if door_watch is not None:
                        door_watch.stop()
                except Exception:
                    pass
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            try:
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None
        event.accept()
