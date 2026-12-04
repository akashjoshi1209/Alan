"""Always-listening voice mode for Neon.

The microphone, transcribed utterance stream, wake phrase handling and spoken
reply all live in this module. It deliberately has no Qt or HTTP dependency:
``neon_server`` supplies the response path and ``window_neon`` only owns the
manager's lifecycle.

Only one recorder process is kept alive. The recorder flushes each speech
burst and prints one structured ``transcript`` line per final result, so no
per-utterance subprocess or microphone hand-off is needed.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

logger = logging.getLogger("alan.desktop.hands_free")

#: Spoken when "Alan, wake up" arrives without a same-breath command.
ACKNOWLEDGEMENT = "Yes, I'm listening."

#: Never put a credential-shaped token into a log line or status response.
_SECRET_RE = re.compile(
    r"\b(?:nvapi-[A-Za-z0-9_-]+|gsk_[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]+"
    r"|[A-Za-z0-9_-]{24,})\b",
    re.IGNORECASE,
)


def _diagnostic_text(value: object) -> str:
    """Make a short, credential-safe preview of a transcript or error."""
    text = str(value or "").replace("\n", " ").replace("\r", " ")
    return _SECRET_RE.sub("***", text)[:200]


_WAKE_RE = re.compile(
    r"\balan\b[\s,]*\bwake\b[\s,]*\bup\b[\s,:!.\-]*", re.IGNORECASE
)
_OFF_RE = re.compile(
    r"\balan\b[\s,]*\b(?:go\s+to\s+sleep|stop\s+listening)\b", re.IGNORECASE
)


class VoiceSessionState(Enum):
    """Conversational session lifecycle for Voice Mode.

    Only the manager owns transitions; the state machine's ``decide()`` is a
    pure input rule that recommends an action for one transcript.
    """

    DISABLED = "disabled"      # Voice Mode off; no capture.
    STARTING = "starting"      # Sidecar/recorder being brought up.
    IDLE = "idle"              # Session active, waiting for speech.
    LISTENING = "listening"    # Recorder open, capturing audio.
    USER_SPEAKING = "user_speaking"  # VAD: speech in progress.
    PROCESSING = "processing"  # Final transcript sent to the orchestrator.
    ALAN_SPEAKING = "alan_speaking"  # TTS playback in progress.
    INTERRUPTING = "interrupting"    # Barge-in: stopping playback, clearing stale state.
    RECOVERING = "recovering"  # Recorder/sidecar down; attempting recovery.
    ERROR = "error"            # Recovery failed; needs user action.
    STOPPING = "stopping"      # Session being torn down.


@dataclass(frozen=True)
class Decision:
    """What the state machine wants the manager to do with one utterance."""

    kind: str
    text: str = ""
    stop_speech: bool = False


class HandsFreeStateMachine:
    """Conversational turn rules, safe to test without audio.

    Inside an active Voice Mode session the wake phrase is NOT required
    between turns: any finalised transcript is treated as a command. The wake
    phrase only activates Voice Mode from DISABLED. The off phrase ends the
    session. While Alan is speaking, only wake/off may interrupt (no AEC yet).
    """

    def __init__(self) -> None:
        self.session_state = VoiceSessionState.DISABLED
        self._awake_for_command = False  # legacy compatibility: wake-gated turn

    def activate(self) -> None:
        self.session_state = VoiceSessionState.IDLE

    def deactivate(self) -> None:
        self.session_state = VoiceSessionState.DISABLED
        self._awake_for_command = False

    def set_listening(self) -> None:
        if self.session_state in (
            VoiceSessionState.DISABLED,
            VoiceSessionState.STOPPING,
        ):
            return
        self.session_state = VoiceSessionState.LISTENING

    def set_idle(self) -> None:
        if self.session_state == VoiceSessionState.DISABLED:
            return
        self.session_state = VoiceSessionState.IDLE

    def set_processing(self) -> None:
        self.session_state = VoiceSessionState.PROCESSING

    def set_alan_speaking(self) -> None:
        self.session_state = VoiceSessionState.ALAN_SPEAKING

    def set_interrupting(self) -> None:
        self.session_state = VoiceSessionState.INTERRUPTING

    def set_recovering(self) -> None:
        self.session_state = VoiceSessionState.RECOVERING

    def set_error(self) -> None:
        self.session_state = VoiceSessionState.ERROR

    def set_idle_after_speaking(self) -> None:
        """Return to LISTENING after Alan finishes speaking.

        Called from the playback-finished callback so the session does not
        remain stuck in ALAN_SPEAKING once TTS has drained.
        """
        if self.session_state in (
            VoiceSessionState.ALAN_SPEAKING,
            VoiceSessionState.PROCESSING,
        ):
            self.session_state = VoiceSessionState.LISTENING

    def is_active(self) -> bool:
        return self.session_state != VoiceSessionState.DISABLED

    def decide(self, text: str, *, speaking: bool = False) -> Decision:
        text = (text or "").strip()
        if not text:
            return Decision("ignore")

        if _OFF_RE.search(text):
            self.deactivate()
            return Decision("off", stop_speech=True)

        wake = _WAKE_RE.search(text)
        if wake:
            # Wake phrase activates Voice Mode from DISABLED; inside a session
            # it also acts as a same-breath command / barge-in.
            if not self.is_active():
                self.activate()
            remainder = text[wake.end():].strip()
            stop_speech = bool(speaking) or bool(
                re.search(r"\bstop\b", remainder, re.IGNORECASE)
            )
            return Decision("wake", remainder, stop_speech)

        # While Alan is speaking there is no AEC, so ordinary playback audio
        # would be transcribed as the user. Only wake/off interrupt.
        if speaking:
            return Decision("ignore")

        # Active conversational session: any finalised transcript is a command.
        # No wake phrase is required between turns.
        if self.is_active():
            return Decision("command", text)

        # DISABLED and not a wake/off phrase: ignore.
        return Decision("ignore")


def parse_transcript_line(line: str) -> dict | None:
    """Return a recorder ``transcript`` or ``partial`` payload, or None.

    ``type == "transcript"`` is a finalised utterance -- safe to dispatch.
    ``type == "partial"`` is live recognition feedback -- never dispatched,
    used only for UI feedback.
    """
    try:
        payload = json.loads(line)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("type") not in ("transcript", "partial"):
        return None
    text = payload.get("text")
    if not isinstance(text, str):
        return None
    return payload


class HandsFreeManager:
    """Own one continuous recorder and turn its transcripts into replies."""

    def __init__(
        self,
        *,
        settings,
        command_builder: Callable[..., list[str]],
        process_factory: Callable[..., object] = subprocess.Popen,
        control_path_factory: Callable[[], str],
        write_control: Callable[[str, str], bool],
        speak: Callable[[str], object],
        respond: Callable[[str], object],
        stop_speaking: Callable[[], object],
        speaking: Callable[[], bool],
        mic_lock: threading.Lock,
        auto_restart: bool = True,
        health_interval: float = 1.0,
        restart_delay: float = 1.0,
        max_restarts: int = 3,
        stable_run_seconds: float = 10.0,
        stop_wait_seconds: float = 5.0,
        flap_window_seconds: float = 5.0,
        max_flaps: int = 5,
        dedup_window_seconds: float = 2.0,
        echo_tail_seconds: float = 0.5,
        on_playback_finished: Optional[Callable[..., None]] = None,
    ) -> None:
        self.settings = settings
        self._command_builder = command_builder
        self._process_factory = process_factory
        self._control_path_factory = control_path_factory
        self._write_control = write_control
        self._speak = speak
        self._respond = respond
        self._stop_speaking = stop_speaking
        self._speaking = speaking
        self._mic_lock = mic_lock
        self._state = HandsFreeStateMachine()
        self._state_lock = threading.RLock()
        self._process = None
        self._control_path = ""
        self._mic_owned = False
        self._threads: list[threading.Thread] = []
        self.auto_restart = bool(auto_restart)
        self.health_interval = max(0.05, float(health_interval))
        self.restart_delay = max(0.0, float(restart_delay))
        self.max_restarts = max(0, int(max_restarts))
        self.stable_run_seconds = max(0.0, float(stable_run_seconds))
        self.stop_wait_seconds = max(0.0, float(stop_wait_seconds))
        # Circuit breaker: a recorder that exits within the flap window right
        # after spawn (for example, no usable microphone) must not spin forever.
        self.flap_window_seconds = max(0.0, float(flap_window_seconds))
        self.max_flaps = max(0, int(max_flaps))
        self._consecutive_flaps = 0
        self._recovery_paused = False
        self._last_exit_code: int | None = None
        self._last_exit_reason = ""
        self._stopping = False
        self._health_stop = threading.Event()
        self._health_generation = 0
        self._health_thread: threading.Thread | None = None
        self._restart_attempts = 0
        self._spawned_at: float | None = None
        self._status_note = "hands-free is off"
        self._last_transcript = ""
        self._last_partial = ""
        self._last_dispatched_transcript = ""
        self._last_dispatched_at: float = 0.0
        self.dedup_window_seconds = max(0.0, float(dedup_window_seconds))
        self._last_decision = ""
        self._last_action = ""
        self._last_error = ""
        # Called (best-effort) when TTS playback drains, so the session
        # returns to LISTENING instead of staying stuck in ALAN_SPEAKING.
        self._on_playback_finished = on_playback_finished
        #: Half-duplex echo protection. During TTS playback, microphone
        #: transcripts are discarded so Alan's own voice is never treated
        #: as user input.  An echo tail after playback prevents stale
        #: delayed transcripts from entering the pipeline.
        self._capture_paused = False
        self._echo_tail_until: float | None = None
        self.echo_tail_seconds = max(0.0, float(echo_tail_seconds))
        #: Exactly-once guard for playback completion callbacks.  A stale
        #: callback from an older TTS generation must not pause/resume the mic
        #: or move the conversation state after a newer turn has begun.
        self._last_playback_request_id = ""
        self._expected_playback_request_id = ""
        #: Microphone mute state.  Separate from voice_session_active:
        #: muting pauses mic input but keeps the session, conversation
        #: history, and TTS output alive.
        self._microphone_muted = False

    def owns_mic(self) -> bool:
        with self._state_lock:
            if not self._mic_owned:
                return False
            if self._stopping:
                # The recorder may still be draining its final result. Keep
                # the manual mic route blocked until stop() has waited for the
                # device to be released.
                return True
            process = self._process
            if process is not None and process.poll() is not None:
                # A dead recorder must not keep the manual mic button blocked.
                self._release_mic_locked()
                self._process = None
                self._control_path = ""
            return self._mic_owned

    @staticmethod
    def _monotonic() -> float:
        """Clock seam used by the echo-tail guard."""
        return time.monotonic()

    def capture_paused(self) -> bool:
        """True while microphone transcripts are being discarded during TTS."""
        with self._state_lock:
            if self._capture_paused:
                return True
            if (
                self._echo_tail_until is not None
                and self._monotonic() < self._echo_tail_until
            ):
                return True
            return False

    def _stop_capture_locked(self, *, note: str) -> tuple[object | None, str]:
        """Detach the live recorder from the manager under the state lock.

        The health monitor is generation-stamped before the recorder is
        stopped, otherwise it would immediately respawn the microphone in the
        middle of TTS playback.
        """
        self._capture_paused = True
        self._echo_tail_until = None
        self._status_note = note
        self._health_generation += 1
        self._health_stop.set()
        process = self._process
        control_path = self._control_path
        self._process = None
        self._control_path = ""
        self._threads = []
        return process, control_path

    def _finish_capture_stop(
        self, process: object | None, control_path: str, *, note: str
    ) -> None:
        """Ask the recorder to stop, wait for it, then free the mic lock."""
        if process is not None and control_path:
            try:
                self._write_control(control_path, "stop")
            except Exception:
                logger.exception("[hands-free] capture stop request failed")
        if process is not None:
            self._wait_for_recorder_exit(process)
        with self._state_lock:
            self._release_mic_locked()
        logger.info("[hands-free] %s", note)

    def pause_capture(self) -> None:
        """Stop microphone capture before TTS playback begins.

        Stops the real recorder subprocess so no microphone frames reach
        Whisper while Alan is speaking.  The mic lock is released and
        re-acquired when capture resumes.  The voice session stays active.
        """
        with self._state_lock:
            process, control_path = self._stop_capture_locked(
                note="microphone paused during playback"
            )
        self._finish_capture_stop(
            process, control_path, note="capture paused: recorder stopped"
        )

    def resume_capture(self) -> None:
        """Resume microphone capture after TTS playback and the echo tail."""
        with self._state_lock:
            if self._microphone_muted:
                return
            self._capture_paused = False
            self._echo_tail_until = self._monotonic() + self.echo_tail_seconds
            self._status_note = "echo tail; microphone resumes shortly"
        ok, note = self._spawn(reset_failures=True)
        if ok:
            self._ensure_health_thread()
        else:
            with self._state_lock:
                self._status_note = note
            logger.warning("[hands-free] capture resume failed: %s", note)

    def release_capture(self) -> None:
        """Clear playback gating and always restart capture on failure.

        Called when synthesis/playback refuses or fails.  A failure must never
        leave the microphone paused forever.
        """
        with self._state_lock:
            was_paused = self._capture_paused
            self._echo_tail_until = None
            self._capture_paused = False
            if self._microphone_muted:
                return
            if self._state.is_active():
                self._status_note = "hands-free listening"
        ok, note = self._spawn(reset_failures=True) if was_paused else (True, "")
        if ok:
            self._ensure_health_thread()
        elif not ok:
            with self._state_lock:
                self._status_note = note
            logger.warning("[hands-free] capture release failed: %s", note)

    def mute_microphone(self) -> bool:
        """Mute microphone input without ending the voice session."""
        with self._state_lock:
            if not self._state.is_active():
                return False
            self._microphone_muted = True
            process, control_path = self._stop_capture_locked(note="microphone muted")
        self._finish_capture_stop(process, control_path, note="microphone muted")
        return True

    def unmute_microphone(self) -> bool:
        """Unmute microphone input and resume listening in the same session."""
        with self._state_lock:
            if not self._microphone_muted:
                return False
            self._microphone_muted = False
            self._capture_paused = False
            self._echo_tail_until = None
            self._status_note = "hands-free listening"
        ok, note = self._spawn(reset_failures=True)
        if not ok:
            with self._state_lock:
                self._status_note = note
            logger.warning("[hands-free] unmute restart failed: %s", note)
            return False
        self._ensure_health_thread()
        logger.info("[hands-free] microphone unmuted")
        return True

    def is_microphone_muted(self) -> bool:
        """True when the microphone is muted but the voice session is active."""
        with self._state_lock:
            return self._microphone_muted

    def set_idle_after_speaking(self) -> None:
        """Return to LISTENING when the current playback generation drains."""
        with self._state_lock:
            self._state.set_idle_after_speaking()

    def begin_playback_request(self, request_id: object) -> None:
        """Remember the one TTS request whose completion may release the mic."""
        with self._state_lock:
            self._expected_playback_request_id = str(request_id or "")

    def on_playback_started(self, request_id: object = None) -> None:
        """Claim ``ALAN_SPEAKING`` only for the current playback request."""
        request = str(request_id or "")
        with self._state_lock:
            if self._stopping or not self._state.is_active():
                return
            expected = self._expected_playback_request_id
            if expected and request and request != expected:
                return
            if request and not expected:
                self._expected_playback_request_id = request
            self._state.set_alan_speaking()

    def on_playback_finished(
        self, request_id: object = None, ok: bool = True, note: str = ""
    ) -> None:
        """Exactly-once, stale-safe completion hook from the TTS adapter."""
        request = str(request_id or "")
        with self._state_lock:
            if self._stopping or not self._state.is_active():
                return
            expected = self._expected_playback_request_id
            if expected and request and request != expected:
                return
            if request:
                if request == self._last_playback_request_id:
                    return
                self._last_playback_request_id = request
            if expected and request == expected:
                self._expected_playback_request_id = ""
            if note and not ok:
                self._record(error=note)
            should_resume = self._capture_paused and not self._microphone_muted
        if should_resume:
            self.resume_capture()
        self.set_idle_after_speaking()

    def list_input_devices(self) -> tuple[bool, list[dict], str]:
        """Enumerate available microphones through the sidecar interpreter.

        Delegates to ``alan.voice.list_input_devices`` which runs the recorder
        interpreter (the only environment with PyAudio). Returns
        ``(ok, devices, error)``.
        """
        from ..voice import list_input_devices as _voice_list_input_devices

        return _voice_list_input_devices()

    def status(self) -> dict:
        with self._state_lock:
            process = self._process
            running = bool(
                self._mic_owned and process is not None and process.poll() is None
            )
            note = self._status_note
            if not running and note.startswith("hands-free listening"):
                note = (
                    "voice mode enabled; recorder not running"
                    if self._state.is_active()
                    else "voice mode is off"
                )
            session_state = self._state.session_state.value
            if self._recovery_paused:
                session_state = "error"
            elif not self._state.is_active():
                session_state = "disabled"
            return {
                "enabled": self._state.is_active(),
                "session_state": session_state,
                "running": running,
                "recovery_paused": self._recovery_paused,
                "note": note,
                "device": getattr(self.settings, "device", -1),
                "device_name": getattr(self.settings, "input_device", ""),
                "last_exit_code": self._last_exit_code,
                "last_exit_reason": self._last_exit_reason,
                "last_transcript": self._last_transcript,
                "last_partial": self._last_partial,
                "last_decision": self._last_decision,
                "last_action": self._last_action,
                "last_error": self._last_error,
                "capture_paused": self.capture_paused(),
                "microphone_muted": self.is_microphone_muted(),
            }

    def _record(
        self,
        *,
        decision: str = "",
        action: str = "",
        error: object | None = None,
    ) -> None:
        """Update the credential-safe diagnostics exposed by hands-free status."""
        with self._state_lock:
            if decision:
                self._last_decision = decision
            if action:
                self._last_action = action
            if error is not None:
                self._last_error = _diagnostic_text(error)

    def _release_mic_locked(self) -> None:
        if not self._mic_owned:
            return
        try:
            self._mic_lock.release()
        except RuntimeError:
            pass
        self._mic_owned = False

    def _clear_dead_session_locked(self) -> None:
        process = self._process
        if self._mic_owned and process is not None and process.poll() is not None:
            logger.warning("[hands-free] recorder exited; clearing stale session")
            self._release_mic_locked()
            self._process = None
            self._control_path = ""

    def _spawn(self, *, reset_failures: bool = False) -> tuple[bool, str]:
        """Start one recorder. The caller owns the health thread lifecycle."""
        with self._state_lock:
            self._clear_dead_session_locked()
            if reset_failures:
                self._restart_attempts = 0
            if not self.settings.enabled or not self.settings.hands_free_enabled:
                return False, "hands-free is off; enable it in [voice] settings"
            if self._mic_owned and self._process is not None \
                    and self._process.poll() is None:
                return True, "hands-free is already listening"
            if not self._mic_lock.acquire(blocking=False):
                return False, "the microphone is already in use"

            try:
                control_path = self._control_path_factory()
                command = self._command_builder(
                    self.settings, control_path=control_path, continuous=True
                )
                child_env = os.environ.copy()
                if getattr(self.settings, "api_key", ""):
                    child_env["WF_API_KEY"] = self.settings.api_key
                process = self._process_factory(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=child_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:
                self._release_mic_locked()
                logger.error("hands-free start failed: %s: %s", type(exc).__name__, exc)
                return False, f"could not start hands-free: {type(exc).__name__}"

            self._process = process
            self._control_path = control_path
            self._mic_owned = True
            self._state.activate()
            self._state.set_listening()
            self._spawned_at = time.monotonic()
            self._status_note = "hands-free listening"
            self._threads = [
                threading.Thread(
                    target=self._pump_stdout, args=(process,), daemon=True,
                    name="hands-free-transcripts",
                ),
                threading.Thread(
                    target=self._pump_stderr, args=(process,), daemon=True,
                    name="hands-free-errors",
                ),
            ]
            for thread in self._threads:
                thread.start()
            logger.info("[hands-free] listening (pid=%s)", getattr(process, "pid", "?"))
            return True, self._status_note

    def start(self) -> tuple[bool, str]:
        ok, note = self._spawn(reset_failures=True)
        if ok:
            self._ensure_health_thread()
        return ok, note

    def _ensure_health_thread(self) -> None:
        if not self.auto_restart:
            return
        with self._state_lock:
            self._health_generation += 1
            generation = self._health_generation
            self._health_stop.clear()
            thread = threading.Thread(
                target=self._health_loop,
                args=(generation,),
                daemon=True,
                name="hands-free-health",
            )
            self._health_thread = thread
        thread.start()

    def _health_loop(self, generation: int) -> None:
        """Watch the recorder and recover it if it exits on its own."""
        while not self._health_stop.wait(self.health_interval):
            with self._state_lock:
                if (generation != self._health_generation
                        or not self._state.is_active() or not self._mic_owned):
                    return
                process = self._process
            if process is None:
                return
            try:
                exited = process.poll() is not None
            except Exception:
                exited = True
            if not exited:
                continue
            self._recover_exited(process, generation)
            # Keep watching. A successful recovery replaces ``self._process``;
            # returning here would leave the replacement unmonitored and a
            # second crash would wedge the microphone again.
            continue

    def _recover_exited(self, process, generation: int) -> None:
        with self._state_lock:
            if (generation != self._health_generation
                    or self._process is not process or not self._state.is_active()):
                return
            was_active = self._state.is_active()
            try:
                exit_code = process.poll()
            except Exception:
                exit_code = None
            self._last_exit_code = exit_code
            if exit_code is not None:
                self._last_exit_reason = f"recorder exited with code {exit_code}"
            else:
                self._last_exit_reason = "recorder exited"
            # A recorder that survived a real session has earned a clean
            # failure budget. Immediate exits (for example, no microphone)
            # must accumulate so a broken device cannot spin forever.
            spawned_at = self._spawned_at
            is_flap = False
            if spawned_at is not None and (
                time.monotonic() - spawned_at < self.flap_window_seconds
            ):
                is_flap = True
                self._consecutive_flaps += 1
            elif spawned_at is not None:
                self._consecutive_flaps = 0
            if spawned_at is not None and (
                time.monotonic() - spawned_at >= self.stable_run_seconds
            ):
                self._restart_attempts = 0
            # Circuit breaker: stop restarting when the recorder keeps flapping.
            if self.max_flaps and self._consecutive_flaps >= self.max_flaps:
                self._recovery_paused = True
                self._state.deactivate()
                self._release_mic_locked()
                self._process = None
                self._control_path = ""
                self._spawned_at = None
                self._status_note = "hands-free stopped after repeated recorder failures"
                logger.error(
                    "[hands-free] recovery paused after %s consecutive flaps",
                    self._consecutive_flaps,
                )
                return
            self._release_mic_locked()
            self._process = None
            self._control_path = ""
            self._spawned_at = None
            self._status_note = "recorder exited; restarting"

        attempt = self._restart_attempts + 1
        if attempt > self.max_restarts:
            logger.error("[hands-free] recorder failed %s times; giving up", attempt - 1)
            with self._state_lock:
                self._state.deactivate()
                self._spawned_at = None
                self._status_note = "hands-free stopped after repeated recorder failures"
            return

        if self._health_stop.wait(self.restart_delay * (2 ** (attempt - 1))):
            return
        ok, note = self._spawn()
        with self._state_lock:
            if generation != self._health_generation:
                return
            if ok:
                if was_active:
                    self._state.activate()
                else:
                    self._state.deactivate()
                self._restart_attempts = attempt
                self._consecutive_flaps = 0
                self._recovery_paused = False
                self._status_note = "hands-free listening (recovered)"
                logger.warning("[hands-free] recorder recovered")
            else:
                self._restart_attempts = attempt
                self._status_note = note

    def _wait_for_recorder_exit(self, process) -> None:
        """Give the recorder time to close its mic before releasing the lock.

        A ``small.pt`` final drain can take seconds. Releasing the lock when
        the stop file is written would let a manual recorder contend for the
        same device while the hands-free recorder still owns it.
        """
        if process is None:
            return
        try:
            if process.poll() is not None:
                return
        except Exception:
            return
        try:
            process.wait(timeout=self.stop_wait_seconds)
            return
        except subprocess.TimeoutExpired:
            logger.warning("[hands-free] recorder did not exit after stop request")
        except Exception:
            logger.exception("[hands-free] recorder wait failed")
            return
        try:
            process.terminate()
        except Exception:
            logger.exception("hands-free recorder terminate failed")
        try:
            process.wait(timeout=1.0)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception:
            logger.exception("[hands-free] recorder wait after terminate failed")
            return
        try:
            process.kill()
        except Exception:
            logger.exception("hands-free recorder kill failed")
        try:
            process.wait(timeout=1.0)
        except Exception:
            logger.exception("[hands-free] recorder wait after kill failed")

    def stop(self) -> tuple[bool, str]:
        with self._state_lock:
            if self._stopping:
                return True, self._status_note
            self._stopping = True
            self._health_generation += 1
            self._health_stop.set()
            self._state.deactivate()
            try:
                self._stop_speaking()
            except Exception:
                logger.exception("hands-free failed to stop speech")
            control_path = self._control_path
            process = self._process
            try:
                if control_path and not self._write_control(control_path, "stop"):
                    logger.warning("hands-free stop request was not written")
            except Exception:
                logger.exception("hands-free stop request failed")
            self._status_note = "hands-free stopped; waiting for recorder"

        self._wait_for_recorder_exit(process)

        with self._state_lock:
            if self._process is process:
                self._process = None
            self._release_mic_locked()
            self._control_path = ""
            self._spawned_at = None
            # A final transcript can land while stop() is waiting for the
            # recorder to release the mic. Re-assert the disabled state here so
            # that late wake/command decisions cannot re-enable hands-free.
            self._state.deactivate()
            self._stopping = False
            self._status_note = "hands-free stopped"
            # Clear dedup state so a new session is not suppressed by a
            # transcript dispatched in the previous session.
            self._last_dispatched_transcript = ""
            self._last_dispatched_at = 0.0
            # Clear mute state so a new session starts unmuted.
            self._microphone_muted = False
            logger.info("[hands-free] stopped")
            return True, self._status_note

    def handle_line(self, line: str) -> None:
        payload = parse_transcript_line(line)
        if payload is None:
            return
        text = (payload.get("text") or "").strip()
        if not text:
            return

        safe_text = _diagnostic_text(text)
        msg_type = payload.get("type")

        # If microphone capture is paused during TTS playback or in the
        # echo tail, discard all transcripts so Alan's own voice is never
        # treated as user input.  Partials are also discarded -- they would
        # otherwise update the UI with words spoken by Alan himself.
        if self.capture_paused():
            logger.info(
                "[hands-free] transcript discarded during playback: %s",
                safe_text,
            )
            return

        # Partials are live recognition feedback only -- never dispatched.
        # They update the UI-facing partial preview so the operator can see
        # words landing as they speak.
        if msg_type == "partial":
            with self._state_lock:
                self._last_partial = safe_text
            logger.info("[hands-free] partial: %s", safe_text)
            return

        # ``type == "transcript"`` is a finalised utterance: dispatch it.
        with self._state_lock:
            self._last_transcript = safe_text
            self._last_decision = ""
            self._last_action = ""
            self._last_error = ""
        logger.info("[hands-free] transcript: %s", safe_text)

        try:
            speaking = bool(self._speaking())
            decision = self._state.decide(text, speaking=speaking)
        except Exception as exc:
            self._record(action="state-machine-failed", error=exc)
            logger.exception("hands-free state machine failed")
            return
        self._record(decision=decision.kind)

        action = "ignored"
        if decision.kind == "off":
            action = "off"
            self.stop()
        elif decision.kind != "ignore":
            if decision.stop_speech:
                try:
                    self._stop_speaking()
                except Exception as exc:
                    self._record(error=exc)
                    logger.exception("hands-free barge-in failed")

            if decision.kind == "wake":
                if decision.text:
                    now = time.monotonic()
                    with self._state_lock:
                        is_dup = (
                            decision.text == self._last_dispatched_transcript
                            and now - self._last_dispatched_at
                            <= self.dedup_window_seconds
                        )
                        if not is_dup:
                            self._last_dispatched_transcript = decision.text
                            self._last_dispatched_at = now
                    if is_dup:
                        action = "duplicate-suppressed"
                    else:
                        self._state.set_processing()
                        try:
                            action = self._dispatch(decision.text)
                        except Exception as exc:
                            action = "response-failed"
                            self._record(error=exc)
                            logger.exception("hands-free response failed")
                            self._state.set_idle_after_speaking()
                        else:
                            # Do not claim ALAN_SPEAKING here.  The adapter
                            # signals it when PCM is actually submitted to the
                            # sidecar; completion returns us to LISTENING.
                            pass
                else:
                    action = "acknowledgement"
                    try:
                        accepted = self._speak(ACKNOWLEDGEMENT)
                        if accepted is False:
                            action = "acknowledgement-refused"
                            self._state.set_idle_after_speaking()
                        # A real ack claims ALAN_SPEAKING only when its
                        # playback-started callback fires.
                    except Exception as exc:
                        action = "acknowledgement-failed"
                        self._record(error=exc)
                        logger.exception("hands-free acknowledgement failed")
                        self._state.set_idle_after_speaking()
            elif decision.kind == "command":
                now = time.monotonic()
                with self._state_lock:
                    is_dup = (
                        decision.text == self._last_dispatched_transcript
                        and now - self._last_dispatched_at
                        <= self.dedup_window_seconds
                    )
                    if not is_dup:
                        self._last_dispatched_transcript = decision.text
                        self._last_dispatched_at = now
                if is_dup:
                    action = "duplicate-suppressed"
                else:
                    self._state.set_processing()
                    try:
                        action = self._dispatch(decision.text)
                    except Exception as exc:
                        action = "response-failed"
                        self._record(error=exc)
                        logger.exception("hands-free response failed")
                        self._state.set_idle_after_speaking()
                    else:
                        if action in ("speech-refused", "response-failed"):
                            self._state.set_idle_after_speaking()
                        # Otherwise wait for the real playback-started signal.

        self._record(action=action)
        logger.info(
            "[hands-free] decision=%s speaking=%s action=%s",
            decision.kind, speaking, action,
        )

    def _dispatch(self, text: str) -> str:
        try:
            accepted = self._respond(text)
            # An explicit False means the LLM/TTS path refused the turn. The
            # chat reply may still exist, but Alan must not claim to be
            # speaking and the mic must not remain paused.
            if accepted is False:
                return "speech-refused"
            return "dispatched"
        except Exception as exc:
            self._record(error=exc)
            logger.exception("hands-free response failed")
            return "response-failed"

    def _pump_stdout(self, process) -> None:
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        try:
            for line in stream:
                self.handle_line(line)
        except Exception:
            logger.exception("hands-free transcript stream failed")

    def _pump_stderr(self, process) -> None:
        stream = getattr(process, "stderr", None)
        if stream is None:
            return
        try:
            for line in stream:
                message = line.strip()
                if message:
                    logger.warning("[hands-free] recorder: %s", message[:500])
        except Exception:
            logger.exception("hands-free diagnostics stream failed")
