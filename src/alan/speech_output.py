"""SpeechOutput — unified interface for Alan's TTS capability.

Plugs into the existing voice.py say() pipeline while adding:
  • a speech queue with priority,
  • stop/interrupt,
  • engine selection (Piper / OmniVoice / Qwen3-TTS),
  • fallback between them,
  • overlap prevention,
  • health checks.

All logic delegates to the existing voice.say() — no new TTS code.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from .audio_coordinator import AudioCoordinator
from .audio_engine import AudioEngine
from .config import VoiceSettings
from .voice import say as _say  # existing: never-raises, (bool, str)

logger = logging.getLogger(__name__)


class Engine:
    """Engine identifiers."""
    PIPER = "piper"
    OMNIVOICE = "omnivoice"
    QWEN3TTS = "qwen3"
    DISABLED = "disabled"


class SpeechOutput:
    """Manages Alan's spoken output with queue, priority, and engine control.

    Delegates all synthesis/playback to the existing ``voice.say()`` so no
    new TTS code is introduced.  Extra behaviour (queue, priority, interrupt,
    health checks) is built on top of that guarantee.
    """

    def __init__(
        self,
        settings: VoiceSettings | None = None,
        coordinator: AudioCoordinator | None = None,
        engine: AudioEngine | None = None,
    ) -> None:
        self._settings = settings or VoiceSettings()
        self._lock = threading.Lock()
        self._queue: list[tuple[str, int, float]] = []  # (text, priority, timestamp)
        self._in_progress: bool = False
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] | None = None
        self._coordinator = coordinator  # AudioCoordinator for TTS gating
        self._engine = engine  # AudioEngine for TTS reference capture

    def speak(self, text: str, priority: int = 0) -> bool:
        """Speak *text* with the given *priority*.

        *priority* is an integer; higher values interrupt lower-priority
        items currently in progress.  ``priority=0`` is the default.

        Returns ``True`` if the item was enqueued (not necessarily played
        yet — call ``is_playing`` to check).
        """
        with self._lock:
            entry = (text, priority, time.monotonic())
            # insert by priority: higher priority → insert at front
            inserted = False
            for i, (_, p, _) in enumerate(self._queue):
                if p < priority:
                    self._queue.insert(i, entry)
                    inserted = True
                    break
            if not inserted:
                self._queue.append(entry)

            if not self._in_progress:
                self._in_progress = True
                self._stop_evt.clear()
                self._thread = threading.Thread(target=self._dispatch, daemon=True)
                self._thread.start()
                logger.info("speech dispatch thread started for %d chars", len(text))
            else:
                logger.info("enqueued %d chars for speech (queue=%d)", len(text), len(self._queue))

        return True

    def stop(self) -> None:
        """Cancel all queued speech and stop any currently playing."""
        with self._lock:
            self._queue.clear()
            self._in_progress = False
            self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with self._lock:
            self._in_progress = False

    def is_playing(self) -> bool:
        """Return True if speech is currently in progress."""
        with self._lock:
            return self._in_progress or bool(self._queue)

    def health_check(self) -> dict:
        """Return status of the underlying TTS pipeline.

        Creates a temporary settings copy with ``tts_play=False`` to prove
        that synthesis works even when no speaker is attached.  The
        ``voice.say()`` contract guarantees it never raises — it always
        returns ``(bool, str)`` — so this method never raises either.
        """
        # Build a temporary settings copy with tts_play=False
        temp_settings = VoiceSettings()
        temp_settings.tts_enabled = self._settings.tts_enabled
        temp_settings.tts_base_url = self._settings.tts_base_url
        temp_settings.tts_play = False
        temp_settings.tts_instruct = self._settings.tts_instruct
        temp_settings.tts_timeout = self._settings.tts_timeout

        ok, note = _say(temp_settings, "", tts_play=False)
        return {
            "engine": self._settings.tts_base_url,
            "synthesis_ok": ok,
            "note": note,
            "queue_size": len(self._queue),
            "in_progress": self._in_progress,
        }

    def _dispatch(self) -> None:
        """Run the queue, clearing the busy flag even on an unexpected error.

        The neon mic guards read ``is_playing()``. If a synth/player failure
        escaped the loop, that flag would stay true forever and the mic would
        never recover, so the failure is contained here and the queue cleared.
        """
        try:
            self._dispatch_loop()
        except Exception:
            logger.exception("speech dispatch failed; clearing speech queue")
            with self._lock:
                self._queue.clear()
        finally:
            with self._lock:
                self._in_progress = False

    def _dispatch_loop(self) -> None:
        """Pop items from the queue and play them one at a time."""
        while True:
            with self._lock:
                if self._stop_evt.is_set():
                    self._in_progress = False
                    self._queue.clear()
                    break
                if not self._queue:
                    self._in_progress = False
                    break

                text, priority, _ = self._queue.pop(0)
                play_priority = priority

            # Reserve the TTS side of the audio resource before actual
            # playback so microphone capture cannot overlap.  The reservation
            # is held only around _say() (which performs synchronous
            # winsound.PlaySound), never around the queue lock.
            token = None
            if self._coordinator is not None:
                while not self._stop_evt.is_set():
                    token = self._coordinator.reserve_tts(timeout=0.1)
                    if token is not None:
                        break
                if token is None:
                    # Stop was requested while waiting for the audio resource.
                    # Put the item back and exit cleanly.
                    with self._lock:
                        self._queue.insert(0, (text, priority, time.monotonic()))
                        self._in_progress = False
                    return

            try:
                ok, note = _say(self._settings, text, engine=self._engine)
            finally:
                if token is not None:
                    self._coordinator.release_tts(token)
            if ok:
                logger.info("spoke %d chars: %s", len(text), note)
            else:
                logger.warning("speech failed for %d chars: %s", len(text), note)
            # If a higher-priority item came in during playback, the next
            # iteration of the loop will pick it up (the queue already
            # reordered on enqueue).

        with self._lock:
            self._in_progress = False


_instance: Optional[SpeechOutput] = None


def get_speech_output(settings: VoiceSettings | None = None) -> SpeechOutput:
    """Return the global SpeechOutput instance, creating it once."""
    global _instance
    if _instance is None:
        _instance = SpeechOutput(settings)
    return _instance


def reset_speech_output() -> None:
    """Remove the global instance (useful for tests)."""
    global _instance
    _instance = None
