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
from typing import Callable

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


@dataclass(frozen=True)
class Decision:
    """What the state machine wants the manager to do with one utterance."""

    kind: str
    text: str = ""
    stop_speech: bool = False


class HandsFreeStateMachine:
    """Pure wake/off/active-utterance rules, safe to test without audio."""

    def __init__(self) -> None:
        self.enabled = False
        self.awake = False

    def set_enabled(self, value: bool) -> None:
        self.enabled = bool(value)
        if not self.enabled:
            self.awake = False

    def decide(self, text: str, *, speaking: bool = False) -> Decision:
        text = (text or "").strip()
        if not text:
            return Decision("ignore")

        if _OFF_RE.search(text):
            self.set_enabled(False)
            return Decision("off", stop_speech=True)

        wake = _WAKE_RE.search(text)
        if wake:
            self.enabled = True
            self.awake = True
            remainder = text[wake.end():].strip()
            # A same-breath command is passed through verbatim; an explicit
            # "stop" is also a valid barge-in while Alan is talking.
            stop_speech = bool(speaking) or bool(
                re.search(r"\bstop\b", remainder, re.IGNORECASE)
            )
            return Decision("wake", remainder, stop_speech)

        # Without acoustic echo cancellation, Alan's own playback will be
        # transcribed. Only the wake and off phrases may interrupt it.
        if speaking:
            return Decision("ignore")

        # ``enabled`` only says the recorder is allowed to run. Commands need
        # the explicit wake phrase first; after that ``awake`` stays true until
        # an off phrase or stop.
        if self.awake:
            return Decision("command", text)
        return Decision("ignore")


def parse_transcript_line(line: str) -> dict | None:
    """Return a recorder ``transcript`` payload, or None for diagnostics."""
    try:
        payload = json.loads(line)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("type") != "transcript":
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
        self._stopping = False
        self._health_stop = threading.Event()
        self._health_generation = 0
        self._health_thread: threading.Thread | None = None
        self._restart_attempts = 0
        self._spawned_at: float | None = None
        self._status_note = "hands-free is off"
        self._last_transcript = ""
        self._last_decision = ""
        self._last_action = ""
        self._last_error = ""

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

    def status(self) -> dict:
        with self._state_lock:
            process = self._process
            running = bool(
                self._mic_owned and process is not None and process.poll() is None
            )
            note = self._status_note
            if not running and note.startswith("hands-free listening"):
                note = (
                    "hands-free enabled; recorder not running"
                    if self._state.enabled
                    else "hands-free is off"
                )
            return {
                "enabled": self._state.enabled,
                "awake": self._state.awake,
                "running": running,
                "note": note,
                "last_transcript": self._last_transcript,
                "last_decision": self._last_decision,
                "last_action": self._last_action,
                "last_error": self._last_error,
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
                )
            except Exception as exc:
                self._release_mic_locked()
                logger.error("hands-free start failed: %s: %s", type(exc).__name__, exc)
                return False, f"could not start hands-free: {type(exc).__name__}"

            self._process = process
            self._control_path = control_path
            self._mic_owned = True
            self._state.set_enabled(True)
            self._state.awake = False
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
                        or not self._state.enabled or not self._mic_owned):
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
                    or self._process is not process or not self._state.enabled):
                return
            was_awake = self._state.awake
            # A recorder that survived a real session has earned a clean
            # failure budget. Immediate exits (for example, no microphone)
            # must accumulate so a broken device cannot spin forever.
            spawned_at = self._spawned_at
            if spawned_at is not None and (
                time.monotonic() - spawned_at >= self.stable_run_seconds
            ):
                self._restart_attempts = 0
            self._release_mic_locked()
            self._process = None
            self._control_path = ""
            self._spawned_at = None
            self._status_note = "recorder exited; restarting"

        attempt = self._restart_attempts + 1
        if attempt > self.max_restarts:
            logger.error("[hands-free] recorder failed %s times; giving up", attempt - 1)
            with self._state_lock:
                self._state.set_enabled(False)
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
                self._state.awake = was_awake
                self._restart_attempts = attempt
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
            self._state.set_enabled(False)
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
            self._state.set_enabled(False)
            self._stopping = False
            self._status_note = "hands-free stopped"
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
                    action = self._dispatch(decision.text)
                else:
                    action = "acknowledgement"
                    try:
                        self._speak(ACKNOWLEDGEMENT)
                    except Exception as exc:
                        action = "acknowledgement-failed"
                        self._record(error=exc)
                        logger.exception("hands-free acknowledgement failed")
            elif decision.kind == "command":
                action = self._dispatch(decision.text)

        self._record(action=action)
        logger.info(
            "[hands-free] decision=%s speaking=%s action=%s",
            decision.kind, speaking, action,
        )

    def _dispatch(self, text: str) -> str:
        try:
            self._respond(text)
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
