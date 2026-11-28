"""Neon-only speech output adapter.

The shared :class:`alan.speech_output.SpeechOutput` only reserves the logical
``AudioCoordinator``.  Neon's audio path also needs the physical speaker
session owned by ``AudioEngine.reserve_tts()``; without it the sidecar never
receives ``playback.start`` and synthesized PCM is silently dropped.

This adapter keeps the shared queue/normalization/chunking behaviour by calling
``voice.say()``, but adds the Neon-specific pieces that make the sound real:

* fail-closed preflight against TTS ``/ready`` and the audio sidecar,
* a real ``playback.start`` reservation held across synthesis and drain,
* paced PCM submission so long replies do not overflow the sidecar buffer,
* cancellation that actually stops the sidecar playback session, and
* status fields that distinguish "queued" from "audibly playing".

Nothing here is imported by the Tk desktop or the CLI.
"""
from __future__ import annotations

import logging
import threading
import time
import wave
from io import BytesIO
from typing import Callable, Optional

from ..speech_output import SpeechOutput
from ..voice import (
    _playback_rate,
    _resample_pcm,
    _synthesize,
    tts_ready,
    say as _voice_say,
)

logger = logging.getLogger(__name__)


class NeonSpeechCancelled(Exception):
    """Internal signal: this playback generation was cancelled."""


class NeonSpeechOutput(SpeechOutput):
    """SpeechOutput with Neon's real audio-sidecar playback lifecycle."""

    def __init__(
        self,
        settings=None,
        coordinator=None,
        engine=None,
        *,
        synthesizer: Optional[Callable] = None,
        player: Optional[Callable[[bytes], None]] = None,
        ready_check: Optional[Callable] = None,
        sleep: Optional[Callable[[float], None]] = None,
        clock: Optional[Callable[[], float]] = None,
        health_ttl: float = 1.0,
        drain_grace: float = 0.08,
    ) -> None:
        super().__init__(settings, coordinator, engine)
        # One lock for both the inherited queue fields and Neon's lifecycle.
        # RLock keeps future nested status/stop calls from deadlocking.
        self._lock = threading.RLock()
        self._state_lock = self._lock
        # Serializes cancel/start transitions so a late stop cannot kill a
        # playback session that a newer speak() has just reserved.
        self._transition_lock = threading.RLock()
        self._synthesizer = synthesizer or _synthesize
        self._player = player
        self._ready_check = ready_check or tts_ready
        self._sleep = sleep or time.sleep
        self._clock = clock or time.monotonic
        self._health_ttl = max(0.0, health_ttl)
        self._drain_grace = max(0.0, drain_grace)

        self._generation = 0
        self._current_priority = 0
        self._speaking = False
        self._last_error = ""
        self._last_note = ""
        self._health_cache_at = 0.0
        self._health_cache: Optional[dict] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def speak(self, text: str, priority: int = 0) -> bool:
        """Accept *text* for audible Neon playback.

        Unlike the shared implementation, acceptance is fail-closed: when the
        TTS sidecar or the audio sidecar cannot support playback, the item is
        not queued and ``False`` is returned.  The chat reply still stands;
        only the sound is refused.
        """
        from ..voice import for_speech  # local import keeps seams patchable

        if not for_speech(text):
            with self._state_lock:
                self._last_error = "nothing to say"
            return False

        health = self.health_check(force=True)
        if not health.get("ok"):
            with self._state_lock:
                self._last_error = str(health.get("note") or "speech output unavailable")
            logger.warning("Neon speech refused: %s", self._last_error)
            return False

        with self._transition_lock:
            preempted_thread = None
            with self._state_lock:
                if self._in_progress and priority > self._current_priority:
                    # Higher priority wins now; do not wait for a long
                    # utterance to finish before the alert can be heard.
                    self._cancel_current_locked(
                        "preempted by higher-priority speech"
                    )
                    preempted_thread = self._thread
            if preempted_thread is not None:
                # Never join while holding the state lock: the worker's
                # finally block needs that same lock to release reservations.
                self._engine_cancel()
                if preempted_thread is not threading.current_thread():
                    preempted_thread.join(timeout=2.0)

            with self._state_lock:
                entry = (text, priority, time.monotonic())
                inserted = False
                for i, (_, queued_priority, _) in enumerate(self._queue):
                    if queued_priority < priority:
                        self._queue.insert(i, entry)
                        inserted = True
                        break
                if not inserted:
                    self._queue.append(entry)

                self._current_priority = priority
                self._last_error = ""
                self._health_cache = None
                if not self._in_progress:
                    self._in_progress = True
                    self._stop_evt.clear()
                    self._thread = threading.Thread(
                        target=self._dispatch,
                        name="neon-speech",
                        daemon=True,
                    )
                    self._thread.start()
        return True

    def stop(self) -> None:
        """Cancel queued speech and stop any sidecar playback session."""
        with self._transition_lock:
            with self._state_lock:
                self._cancel_current_locked("stopped")
                thread = self._thread
            self._engine_cancel()
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2.0)

    def is_playing(self) -> bool:
        """True while Neon speech is queued, synthesizing, or playing.

        The mic guards use this as an echo-prevention bit, so it intentionally
        covers the whole active pipeline.  ``health_check()['audible']`` is the
        narrower "PCM is reaching the speaker right now" signal for the UI.
        """
        with self._state_lock:
            return bool(self._in_progress or self._queue or self._speaking)

    def is_audibly_playing(self) -> bool:
        """True only while an actual sidecar playback session is held."""
        with self._state_lock:
            return bool(self._speaking)

    def _live_state_locked(self) -> dict:
        """Queue/lifecycle fields that must never be served from a cache."""
        return {
            "queue_size": len(self._queue),
            "in_progress": bool(self._in_progress),
            "speaking": bool(self._speaking),
            "audible": bool(self._speaking),
            "last_error": self._last_error,
            "last_note": self._last_note,
        }

    def health_check(self, force: bool = False) -> dict:
        """Fail-closed health report backed by TTS ``/ready`` and the sidecar."""
        now = self._clock()
        cached_payload = None
        with self._state_lock:
            cached = self._health_cache
            if (
                not force
                and cached is not None
                and now - self._health_cache_at < self._health_ttl
            ):
                cached_payload = dict(cached)

        if cached_payload is not None:
            # /ready and sidecar connectivity are expensive; queue state is
            # not.  A cached health report that says "not speaking" while a
            # reply is playing would hide the Stop button and lie to the UI.
            with self._state_lock:
                cached_payload.update(self._live_state_locked())
            return cached_payload

        settings = self._settings
        synthesis_ok = False
        synthesis_note = "not checked"
        try:
            synthesis_ok, synthesis_note = self._ready_check(settings)
        except Exception as exc:  # noqa: BLE001 - health must never raise
            synthesis_note = f"TTS check failed: {exc}"

        playback_ok = False
        playback_note = "audio sidecar unavailable"
        try:
            if self._engine is not None and not self._engine.sidecar_connected():
                # AudioEngine.start() is deliberately lazy; the WebSocket is
                # only opened on first use.  A status read or the first speak()
                # must therefore *ask* the engine to connect, not merely
                # report that no connection exists yet.
                self._engine.connect()
            playback_ok = bool(
                self._engine is not None and self._engine.sidecar_connected()
            )
            if playback_ok:
                playback_note = "audio sidecar connected"
        except Exception as exc:  # noqa: BLE001
            playback_note = f"audio sidecar check failed: {exc}"

        enabled = bool(settings.tts_enabled and settings.tts_play)
        if not settings.tts_enabled:
            note = "speech output is off (\\[voice] tts_enabled = true turns it on)"
        elif not settings.tts_play:
            note = "speech output is synthesis-only (\\[voice] tts_play = true enables sound)"
        elif not synthesis_ok:
            note = synthesis_note
        elif not playback_ok:
            note = playback_note
        else:
            note = "ready: " + synthesis_note

        with self._state_lock:
            payload = {
                "engine": settings.tts_base_url,
                "ok": bool(enabled and synthesis_ok and playback_ok),
                "enabled": bool(settings.tts_enabled),
                "playable": bool(settings.tts_play),
                "synthesis_ok": bool(synthesis_ok),
                "playback_ok": bool(playback_ok),
                "note": note,
                "synthesis_note": synthesis_note,
                "playback_note": playback_note,
            }
            payload.update(self._live_state_locked())
            self._health_cache = payload
            self._health_cache_at = self._clock()
            return dict(payload)

    # ------------------------------------------------------------------
    # Internal lifecycle
    # ------------------------------------------------------------------

    def _cancel_current_locked(self, reason: str) -> None:
        self._generation += 1
        self._stop_evt.set()
        self._queue.clear()
        self._in_progress = False
        self._speaking = False
        self._current_priority = 0
        self._last_error = reason
        self._health_cache = None

    def _engine_cancel(self) -> None:
        if self._engine is None:
            return
        try:
            self._engine.cancel_playback()
        except Exception as exc:  # noqa: BLE001 - stop must remain best-effort
            logger.warning("Neon playback cancel failed: %s", exc)

    def _is_current(self, generation: int) -> bool:
        with self._state_lock:
            return generation == self._generation and not self._stop_evt.is_set()

    def _dispatch(self) -> None:
        generation = self._generation
        try:
            self._dispatch_loop(generation)
        except Exception as exc:  # noqa: BLE001 - never strand the mic guard
            logger.exception("Neon speech dispatch failed")
            with self._state_lock:
                if generation == self._generation:
                    self._queue.clear()
                    self._last_error = str(exc)
        finally:
            with self._state_lock:
                if generation == self._generation:
                    self._in_progress = False
                    self._speaking = False
                    self._current_priority = 0

    def _dispatch_loop(self, generation: int) -> None:
        if not self._is_current(generation):
            return
        if not self.health_check(force=True).get("ok"):
            with self._state_lock:
                if generation == self._generation:
                    self._queue.clear()
                    self._last_error = "speech output unavailable"
            return

        thread_id = threading.get_ident()
        coordinator_token = None
        engine_reserved = False
        try:
            # Hold the logical coordinator token exactly like the shared
            # SpeechOutput does, so microphone capture cannot overlap TTS.
            if self._coordinator is not None:
                while not self._stop_evt.is_set():
                    coordinator_token = self._coordinator.reserve_tts(timeout=0.1)
                    if coordinator_token is not None:
                        break
                if coordinator_token is None:
                    with self._state_lock:
                        if generation == self._generation:
                            self._in_progress = False
                            self._last_error = "audio resource is in use"
                    return

            if self._engine is None or not self._engine.reserve_tts(thread_id):
                raise RuntimeError("audio sidecar refused playback reservation")
            engine_reserved = True

            status = {}
            if hasattr(self._engine, "get_stream_status"):
                status = self._engine.get_stream_status() or {}
            if not (status.get("tts_stream_active") or status.get("playback_session_id")):
                raise RuntimeError("audio sidecar did not confirm playback.start")

            with self._state_lock:
                if generation != self._generation:
                    return
                self._speaking = True

            while True:
                if not self._is_current(generation):
                    break
                with self._state_lock:
                    if not self._queue:
                        break
                    text, _priority, _timestamp = self._queue.pop(0)

                ok, note = _voice_say(
                    self._settings,
                    text,
                    synthesizer=self._make_synthesizer(generation),
                    player=self._make_player(generation),
                )
                with self._state_lock:
                    if generation != self._generation:
                        return
                    if ok:
                        self._last_note = note
                    else:
                        self._last_error = note
        finally:
            with self._state_lock:
                self._speaking = False
            if engine_reserved:
                try:
                    self._engine.release_tts(thread_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Neon playback release failed: %s", exc)
            if coordinator_token is not None:
                try:
                    self._coordinator.release_tts(coordinator_token)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Neon coordinator release failed: %s", exc)

    def _make_synthesizer(self, generation: int) -> Callable:
        def synthesize(settings, text):
            if not self._is_current(generation):
                return b""
            return self._synthesizer(settings, text)

        return synthesize

    def _make_player(self, generation: int) -> Callable[[bytes], None]:
        if self._player is not None:
            custom = self._player

            def play_custom(wav: bytes) -> None:
                if not self._is_current(generation):
                    raise NeonSpeechCancelled("cancelled")
                custom(wav)

            return play_custom
        return lambda wav: self._play_wav_timed(wav, generation)

    def _play_wav_timed(self, wav: bytes, generation: int) -> None:
        """Submit WAV PCM to the sidecar at its real playback rate."""
        if self._engine is None:
            raise RuntimeError("audio engine unavailable")
        with BytesIO(wav) as wav_buf:
            with wave.open(wav_buf, "rb") as wav_file:
                sample_rate = wav_file.getframerate()
                channels = wav_file.getnchannels()
                sample_width = wav_file.getsampwidth()
                pcm = wav_file.readframes(wav_file.getnframes())

        target_rate = _playback_rate(self._engine, sample_rate)
        pcm = _resample_pcm(
            pcm,
            source_rate=sample_rate,
            target_rate=target_rate,
            channels=channels,
            sample_width=sample_width,
        )
        sample_rate = target_rate
        # Keep the same AEC reference buffer the shared voice._play() fills.
        if hasattr(self._engine, "submit_frame"):
            try:
                self._engine.submit_frame(
                    data=pcm,
                    sample_rate=sample_rate,
                    channels=channels,
                    sample_width=sample_width,
                    capture_time_monotonic=self._clock(),
                )
            except Exception as exc:  # noqa: BLE001 - reference is optional
                logger.warning("Neon AEC reference submit failed: %s", exc)
        frames_per_buffer = int(getattr(self._engine, "_frames_per_buffer", 1024))
        frame_bytes = frames_per_buffer * sample_width * channels
        chunks = [
            pcm[i : i + frame_bytes]
            for i in range(0, len(pcm), frame_bytes)
        ]
        if not chunks:
            return

        started = self._clock()
        if hasattr(self._engine, "register_playback_start"):
            self._engine.register_playback_start(started)
        frame_duration = frames_per_buffer / float(sample_rate) if sample_rate else 0.0
        for chunk in chunks:
            if not self._is_current(generation):
                raise NeonSpeechCancelled("cancelled")
            self._engine.submit_output_frame(
                chunk,
                sample_rate=sample_rate,
                channels=channels,
                sample_width=sample_width,
                submit_time_monotonic=self._clock(),
            )
            # submit_output_frame already advances the engine's playback
            # sample counter; registering again would double-count the audio.
            self._sleep(frame_duration)

        # The sidecar has no playback.done event.  Pacing the last frame and
        # allowing a short grace period is the safest available drain signal.
        self._sleep(self._drain_grace)
