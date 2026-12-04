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
import uuid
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


class NeonSpeechTimeout(Exception):
    """A synthesis or playback stage exceeded its bounded deadline."""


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
        synthesis_timeout: float = 180.0,
        playback_timeout: float = 300.0,
        on_playback_started: Optional[Callable[[str], None]] = None,
        on_playback_finished: Optional[Callable[[str, bool, str], None]] = None,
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
        self._synthesis_timeout = max(0.001, synthesis_timeout)
        self._playback_timeout = max(0.001, playback_timeout)
        # Notifications carry a unique request id so stale generations can
        # never release the mic or change the conversation state.  Each
        # accepted speech request gets its own id even when it is queued.
        self._on_playback_started = on_playback_started
        self._on_playback_finished = on_playback_finished

        self._generation = 0
        self._queue_ids: list[str] = []
        self._request_id = ""
        self._request_started_at: Optional[float] = None
        self._notified_started = False
        self._notified_finished = False
        self._finish_on_cancel = False
        self._current_priority = 0
        self._speaking = False
        self._generating = False
        self._playback_started = False
        self._playback_completed = False
        self._last_error = ""
        self._last_note = ""
        self._health_cache_at = 0.0
        self._health_cache: Optional[dict] = None
        self._last_queue_wait_ms = 0.0
        self._last_speech_start_ms = 0.0
        self._active_queued_at: Optional[float] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def speak(
        self,
        text: str,
        priority: int = 0,
        *,
        request_id: Optional[str] = None,
    ) -> bool:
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
                        "preempted by higher-priority speech",
                        emit_finish=False,
                    )
                    preempted_thread = self._thread
            if preempted_thread is not None:
                # Never join while holding the state lock: the worker's
                # finally block needs that same lock to release reservations.
                self._engine_cancel()
                if preempted_thread is not threading.current_thread():
                    preempted_thread.join(timeout=2.0)

            request_id = str(request_id or uuid.uuid4().hex)
            with self._state_lock:
                entry = (text, priority, self._clock())
                inserted = False
                for i, (_, queued_priority, _) in enumerate(self._queue):
                    if queued_priority < priority:
                        self._queue.insert(i, entry)
                        self._queue_ids.insert(i, request_id)
                        inserted = True
                        break
                if not inserted:
                    self._queue.append(entry)
                    self._queue_ids.append(request_id)
                if not self._in_progress:
                    self._request_id = request_id
                    self._request_started_at = self._clock()

                self._current_priority = priority
                self._last_error = ""
                self._health_cache = None
                if not self._in_progress:
                    self._in_progress = True
                    self._stop_evt.clear()
                    self._finish_on_cancel = False
                    self._notified_started = False
                    self._notified_finished = False
                    self._playback_completed = False
                    self._thread = threading.Thread(
                        target=self._dispatch,
                        name="neon-speech",
                        daemon=True,
                    )
                    self._thread.start()
        return True

    def set_playback_callbacks(self, started=None, finished=None) -> None:
        """Bind the hands-free lifecycle notifications after construction."""
        with self._state_lock:
            if started is not None:
                self._on_playback_started = started
            if finished is not None:
                self._on_playback_finished = finished

    def stop(self) -> None:
        """Cancel queued speech and stop any sidecar playback session."""
        with self._transition_lock:
            with self._state_lock:
                self._cancel_current_locked("stopped", emit_finish=True)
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
            "tts_request_active": bool(self._in_progress or self._queue),
            "tts_generating": bool(self._generating),
            "audio_queued": bool(self._queue),
            "audio_playback_active": bool(self._speaking),
            "audio_playback_started": bool(self._playback_started),
            "audio_playback_completed": bool(self._playback_completed),
            "request_id": self._request_id,
            "generation": self._generation,
            "last_error": self._last_error,
            "last_note": self._last_note,
            "last_queue_wait_ms": round(self._last_queue_wait_ms, 3),
            "last_speech_start_ms": round(self._last_speech_start_ms, 3),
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

    def _cancel_current_locked(
        self, reason: str, *, emit_finish: bool = True
    ) -> None:
        self._generation += 1
        self._finish_on_cancel = bool(emit_finish)
        self._stop_evt.set()
        self._queue.clear()
        self._queue_ids.clear()
        self._in_progress = False
        self._speaking = False
        self._generating = False
        self._playback_started = False
        self._current_priority = 0
        self._active_queued_at = None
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
        with self._state_lock:
            request_id = self._request_id
        ok = False
        note = "speech did not finish"
        try:
            ok, note = self._dispatch_loop(generation)
        except NeonSpeechCancelled as exc:
            note = str(exc) or "cancelled"
        except Exception as exc:  # noqa: BLE001 - never strand the mic guard
            logger.exception("Neon speech dispatch failed")
            note = str(exc) or exc.__class__.__name__
            with self._state_lock:
                if generation == self._generation:
                    self._queue.clear()
                    self._queue_ids.clear()
                    self._last_error = note
        finally:
            with self._state_lock:
                stale = generation != self._generation
                cancelled = stale and self._finish_on_cancel
                if not stale or cancelled:
                    if cancelled and not note:
                        note = self._last_error or "stopped"
                    self._in_progress = False
                    self._speaking = False
                    self._generating = False
                    self._current_priority = 0
                    self._request_started_at = None
                    self._playback_completed = True
                    notify = not self._notified_finished
                    self._notified_finished = True
                else:
                    notify = False
            # Notify the hands-free manager that the TTS transaction is over so
            # it can return to LISTENING.  Exactly-once and best-effort: a
            # callback exception must never strand the speech pipeline.
            if notify and self._on_playback_finished is not None:
                try:
                    self._on_playback_finished(request_id, ok, note)
                except Exception:  # noqa: BLE001
                    logger.exception("playback-finished callback failed")

    def _dispatch_loop(self, generation: int) -> tuple[bool, str]:
        if not self._is_current(generation):
            return False, "cancelled"
        if not self.health_check(force=True).get("ok"):
            note = "speech output unavailable"
            with self._state_lock:
                if generation == self._generation:
                    self._queue.clear()
                    self._queue_ids.clear()
                    self._last_error = note
            return False, note

        thread_id = threading.get_ident()
        coordinator_token = None
        engine_reserved = False
        last_ok = False
        last_note = "no speech was played"
        try:
            # Hold the logical coordinator token exactly like the shared
            # SpeechOutput does, so microphone capture cannot overlap TTS.
            if self._coordinator is not None:
                while not self._stop_evt.is_set():
                    coordinator_token = self._coordinator.reserve_tts(timeout=0.1)
                    if coordinator_token is not None:
                        break
                if coordinator_token is None:
                    note = "audio resource is in use"
                    with self._state_lock:
                        if generation == self._generation:
                            self._in_progress = False
                            self._last_error = note
                    return False, note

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
                    return False, "cancelled"

            while True:
                if not self._is_current(generation):
                    raise NeonSpeechCancelled("cancelled")
                with self._state_lock:
                    if not self._queue:
                        break
                    text, _priority, queued_at = self._queue.pop(0)
                    if self._queue_ids:
                        request_id = self._queue_ids.pop(0)
                    else:
                        request_id = uuid.uuid4().hex
                    self._request_id = request_id
                    self._notified_started = False
                    self._active_queued_at = queued_at
                    self._last_queue_wait_ms = max(
                        0.0, (self._clock() - queued_at) * 1000.0
                    )

                last_ok, last_note = _voice_say(
                    self._settings,
                    text,
                    synthesizer=self._make_synthesizer(generation),
                    player=self._make_player(generation, request_id),
                )
                with self._state_lock:
                    if generation != self._generation:
                        return False, "cancelled"
                    if last_ok:
                        self._last_note = last_note
                    else:
                        self._last_error = last_note
            return last_ok, last_note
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

    def _mark_speech_start(self, started: Optional[float] = None) -> None:
        """Record queue-to-audio latency when PCM actually reaches playback."""
        started_at = self._clock() if started is None else started
        with self._state_lock:
            queued_at = self._active_queued_at
            if queued_at is not None:
                self._last_speech_start_ms = max(
                    0.0, (started_at - queued_at) * 1000.0
                )

    def _notify_playback_started(self, request_id: str) -> None:
        """Fire the real-playback signal once per TTS request."""
        with self._state_lock:
            if self._notified_started:
                return
            self._notified_started = True
            self._playback_started = True
            self._speaking = True
        if self._on_playback_started is not None:
            try:
                self._on_playback_started(request_id)
            except Exception:  # noqa: BLE001
                logger.exception("playback-started callback failed")

    def _make_synthesizer(self, generation: int) -> Callable:
        def synthesize(settings, text):
            if not self._is_current(generation):
                raise NeonSpeechCancelled("cancelled")
            started = self._clock()
            with self._state_lock:
                self._generating = True
            try:
                wav = self._synthesizer(settings, text)
            finally:
                with self._state_lock:
                    self._generating = False
            elapsed = self._clock() - started
            if elapsed > self._synthesis_timeout:
                raise NeonSpeechTimeout(
                    f"synthesis deadline exceeded after {elapsed:.1f}s"
                )
            return wav

        return synthesize

    def _make_player(
        self, generation: int, request_id: str
    ) -> Callable[[bytes], None]:
        if self._player is not None:
            custom = self._player

            def play_custom(wav: bytes) -> None:
                if not self._is_current(generation):
                    raise NeonSpeechCancelled("cancelled")
                self._mark_speech_start()
                self._notify_playback_started(request_id)
                custom(wav)

            return play_custom

        def play_timed(wav: bytes) -> None:
            self._play_wav_timed(wav, generation, request_id)

        return play_timed

    def _play_wav_timed(
        self, wav: bytes, generation: int, request_id: str
    ) -> None:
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
        self._mark_speech_start(started)
        frame_duration = frames_per_buffer / float(sample_rate) if sample_rate else 0.0
        first_frame = True
        for chunk in chunks:
            elapsed = self._clock() - started
            if elapsed > self._playback_timeout:
                raise NeonSpeechTimeout(
                    f"playback deadline exceeded after {elapsed:.1f}s"
                )
            if not self._is_current(generation):
                raise NeonSpeechCancelled("cancelled")
            self._engine.submit_output_frame(
                chunk,
                sample_rate=sample_rate,
                channels=channels,
                sample_width=sample_width,
                submit_time_monotonic=self._clock(),
            )
            if first_frame:
                # Only claim real playback after the sidecar accepted PCM.
                self._notify_playback_started(request_id)
                first_frame = False
            # submit_output_frame already advances the engine's playback
            # sample counter; registering again would double-count the audio.
            self._sleep(frame_duration)

        # The sidecar has no playback.done event.  Pacing the last frame and
        # allowing a short grace period is the safest available drain signal.
        self._sleep(self._drain_grace)
