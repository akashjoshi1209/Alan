"""Phase 22 regression tests for the spoken-reply lifecycle.

These tests reproduce the live failure where a completed reply left the
session in ``ALAN_SPEAKING`` while the microphone pause path raised
``AttributeError`` and never resumed capture.  They are headless: recorder
processes, the TTS sidecar and the audio sidecar are injected as fakes.
"""
from __future__ import annotations

import io
import json
import os
import threading
import time
import unittest
import wave
from array import array
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
import sys  # noqa: E402

sys.path.insert(0, str(ROOT / "src"))

from alan.config import VoiceSettings  # noqa: E402
from alan.desktop import neon_server as ns  # noqa: E402
from alan.desktop.hands_free import HandsFreeManager  # noqa: E402
from alan.desktop.neon_speech import NeonSpeechOutput  # noqa: E402


class _Recorder:
    """Small Popen stand-in used by the capture lifecycle tests."""

    def __init__(self):
        self.pid = 4242
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.poll = mock.Mock(return_value=None)
        self.terminate = mock.Mock()
        self.kill = mock.Mock()
        self.wait = mock.Mock(return_value=0)


def _manager(*, auto_restart: bool = False):
    settings = VoiceSettings(enabled=True, hands_free_enabled=True)
    mic_lock = threading.Lock()
    recorders: list[_Recorder] = []

    def process_factory(*_args, **_kwargs):
        recorder = _Recorder()
        recorders.append(recorder)
        return recorder

    manager = HandsFreeManager(
        settings=settings,
        command_builder=lambda _settings, **_kwargs: ["recorder", "--continuous"],
        process_factory=process_factory,
        control_path_factory=lambda: "phase22-control.json",
        write_control=lambda _path, _mode: True,
        speak=lambda text: True,
        respond=lambda text: None,
        stop_speaking=lambda: None,
        speaking=lambda: False,
        mic_lock=mic_lock,
        auto_restart=auto_restart,
        health_interval=0.01,
        restart_delay=0.01,
        stop_wait_seconds=0.05,
        echo_tail_seconds=0.0,
    )
    return manager, mic_lock, recorders


class CaptureLifecycleTest(unittest.TestCase):
    def test_pause_capture_stops_the_real_recorder_and_releases_the_mic(self):
        manager, mic_lock, recorders = _manager()
        self.assertTrue(manager.start()[0])
        self.assertTrue(manager.owns_mic())

        manager.pause_capture()

        self.assertTrue(manager.capture_paused())
        self.assertFalse(manager.status()["running"])
        self.assertTrue(recorders[0].wait.called)
        self.assertFalse(manager.owns_mic())
        self.assertTrue(mic_lock.acquire(blocking=False))
        mic_lock.release()

    def test_resume_capture_restarts_the_recorder(self):
        manager, _mic_lock, recorders = _manager()
        self.assertTrue(manager.start()[0])

        manager.pause_capture()
        manager.resume_capture()

        self.assertEqual(len(recorders), 2)
        self.assertTrue(manager.status()["running"])
        self.assertFalse(manager.capture_paused())

    def test_mute_and_unmute_use_the_real_recorder(self):
        manager, _mic_lock, recorders = _manager()
        self.assertTrue(manager.start()[0])

        self.assertTrue(manager.mute_microphone())
        self.assertTrue(manager.is_microphone_muted())
        self.assertFalse(manager.status()["running"])

        self.assertTrue(manager.unmute_microphone())
        self.assertFalse(manager.is_microphone_muted())
        self.assertEqual(len(recorders), 2)
        self.assertTrue(manager.status()["running"])

    def test_playback_finished_callback_resumes_once_and_is_stale_safe(self):
        manager, _mic_lock, recorders = _manager()
        self.assertTrue(manager.start()[0])
        manager.pause_capture()
        manager._state.set_alan_speaking()

        with mock.patch.object(manager, "_spawn", wraps=manager._spawn) as spawn:
            manager.on_playback_finished("tts-request-1", True, "done")
            self.assertEqual(manager.status()["session_state"], "listening")
            self.assertEqual(spawn.call_count, 1)

            # Duplicate and stale callbacks must not restart the recorder.
            manager.on_playback_finished("tts-request-1", True, "done")
            manager.on_playback_finished("tts-request-0", True, "old")
            self.assertEqual(spawn.call_count, 1)

        self.assertEqual(len(recorders), 2)

    def test_refused_speech_does_not_claim_alan_is_speaking(self):
        manager, _mic_lock, _recorders = _manager()
        self.assertTrue(manager.start()[0])
        manager._speak = lambda _text: False
        manager._respond = lambda _text: False

        manager.handle_line(json.dumps({"type": "transcript", "text": "Alan wake up"}))
        self.assertEqual(manager.status()["session_state"], "listening")
        self.assertFalse(manager.capture_paused())

        manager.handle_line(json.dumps({"type": "transcript", "text": "what time is it"}))
        self.assertEqual(manager.status()["session_state"], "listening")
        self.assertFalse(manager.capture_paused())


class _FakeSpeechOutput:
    def __init__(self, *, result=True, raises=None):
        self.result = result
        self.raises = raises
        self.calls: list[str] = []

    def speak(self, text):
        self.calls.append(text)
        if self.raises is not None:
            raise self.raises
        return self.result


class _FakeHandsFree:
    def __init__(self):
        self.pauses = 0
        self.resumes = 0
        self.releases = 0

    def pause_capture(self):
        self.pauses += 1

    def resume_capture(self):
        self.resumes += 1

    def release_capture(self):
        self.releases += 1


class NeonServerSpeechPathTest(unittest.TestCase):
    def setUp(self):
        self._old_hands_free = ns.hands_free
        self._old_speech = ns.NeonHandler.speech_output
        self.manager = _FakeHandsFree()
        ns.hands_free = self.manager

    def tearDown(self):
        ns.hands_free = self._old_hands_free
        ns.NeonHandler.speech_output = self._old_speech

    def test_speak_refusal_releases_capture(self):
        output = _FakeSpeechOutput(result=False)
        ns.NeonHandler.speech_output = output

        accepted = ns._hands_free_speak("hello")

        self.assertFalse(accepted)
        self.assertEqual(output.calls, ["hello"])
        self.assertEqual(self.manager.pauses, 1)
        self.assertEqual(self.manager.releases, 1)

    def test_speak_exception_releases_capture(self):
        output = _FakeSpeechOutput(raises=RuntimeError("sidecar down"))
        ns.NeonHandler.speech_output = output

        accepted = ns._hands_free_speak("hello")

        self.assertFalse(accepted)
        self.assertEqual(self.manager.pauses, 1)
        self.assertEqual(self.manager.releases, 1)

    def test_empty_reply_does_not_pause_capture_before_llm(self):
        ns.NeonHandler.speech_output = _FakeSpeechOutput()
        with mock.patch.object(ns, "_chat_response", return_value={"reply": ""}):
            accepted = ns._hands_free_respond("hello")

        self.assertFalse(accepted)
        self.assertEqual(self.manager.pauses, 0)

    def test_reply_pauses_once_and_returns_speech_acceptance(self):
        output = _FakeSpeechOutput(result=True)
        ns.NeonHandler.speech_output = output
        with mock.patch.object(ns, "_chat_response", return_value={"reply": "hi there"}):
            accepted = ns._hands_free_respond("hello")

        self.assertTrue(accepted)
        self.assertEqual(self.manager.pauses, 1)
        self.assertEqual(output.calls, ["hi there"])
        self.assertEqual(self.manager.releases, 0)


def _pcm_wav(samples: int = 8000, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(array("h", [800] * samples).tobytes())
    return buf.getvalue()


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class _FakeClock:
    """Clock whose sleep advances time, so deadlines are deterministic."""

    def __init__(self, start: float = 100.0, blocking: bool = False):
        self.now = start
        self.blocking = blocking

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))
        if self.blocking:
            # Let observers see the real-playback window, while keeping the
            # virtual clock deterministic for deadline calculations.
            time.sleep(min(0.01, max(0.0, float(seconds))))


class _TtsCoordinator:
    def __init__(self):
        self._lock = threading.Lock()
        self._owner = None
        self.reservations = 0
        self.releases = 0

    def reserve_tts(self, timeout: float = 0.0):
        with self._lock:
            if self._owner is not None:
                return None
            self._owner = object()
            self.reservations += 1
            return self._owner

    def release_tts(self, token) -> bool:
        with self._lock:
            if token is not self._owner:
                return False
            self._owner = None
            self.releases += 1
            return True


class _TtsEngine:
    def __init__(self, *, fail_submit: bool = False):
        self.connected = True
        self.active = False
        self.messages: list[dict] = []
        self.frames: list[bytes] = []
        self.fail_submit = fail_submit
        self._frames_per_buffer = 512

    def sidecar_connected(self) -> bool:
        return self.connected

    def connect(self) -> bool:
        self.connected = True
        return True

    def reserve_tts(self, thread_id=None) -> bool:
        self.messages.append({"type": "playback.start"})
        self.active = True
        return True

    def release_tts(self, thread_id=None) -> bool:
        self.messages.append({"type": "playback.stop"})
        self.active = False
        return True

    def cancel_playback(self) -> bool:
        self.messages.append({"type": "playback.stop"})
        self.active = False
        return True

    def get_stream_status(self) -> dict:
        return {
            "tts_stream_active": self.active,
            "playback_session_id": "session-1" if self.active else None,
        }

    def get_playback_status(self) -> dict:
        return {"playback_active": self.active}

    def register_playback_start(self, started: float) -> None:
        pass

    def submit_frame(self, **_kwargs) -> None:
        pass

    def submit_output_frame(self, data, **_kwargs) -> None:
        if self.fail_submit:
            raise OSError("playback device disconnected")
        self.frames.append(bytes(data))


class SpeechLifecycleEdgeCaseTest(unittest.TestCase):
    """Headless coverage for every synthesis/playback failure boundary."""

    def setUp(self):
        self.settings = VoiceSettings(
            enabled=True,
            tts_enabled=True,
            tts_play=True,
            tts_base_url="http://127.0.0.1:8182",
        )
        self.clock = _FakeClock(blocking=True)
        self.engine = _TtsEngine()
        self.coordinator = _TtsCoordinator()
        self.callbacks: list[tuple] = []
        self.output = None

    def tearDown(self):
        if self.output is not None:
            self.output.stop()

    def _make_output(self, **kwargs):
        synthesizer = kwargs.pop("synthesizer", None)
        params = dict(
            synthesizer=synthesizer or (lambda settings, text: _pcm_wav()),
            ready_check=lambda settings: (True, "ready on 8182"),
            sleep=self.clock.sleep,
            clock=self.clock,
            on_playback_started=lambda *a, **k: self.callbacks.append(
                ("started", a, k)
            ),
            on_playback_finished=lambda *a, **k: self.callbacks.append(
                ("finished", a, k)
            ),
        )
        params.update(kwargs)
        self.output = NeonSpeechOutput(
            self.settings,
            coordinator=self.coordinator,
            engine=self.engine,
            **params,
        )
        return self.output

    def _last_finished(self):
        finished = [event for event in self.callbacks if event[0] == "finished"]
        self.assertTrue(finished, "no playback-finished callback was emitted")
        return finished[-1]

    def test_empty_audio_is_a_failure_with_one_completion_callback(self):
        output = self._make_output(synthesizer=lambda settings, text: b"")

        self.assertTrue(output.speak("hello"))
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        event = self._last_finished()
        self.assertFalse(event[1][1])
        self.assertIn("no audio", event[1][2])
        self.assertEqual(len([e for e in self.callbacks if e[0] == "finished"]), 1)
        health = output.health_check()
        self.assertTrue(health["audio_playback_completed"])
        self.assertFalse(health["audio_playback_active"])

    def test_corrupt_wav_is_a_failure_and_releases_reservations(self):
        output = self._make_output(synthesizer=lambda settings, text: b"not a wav")

        self.assertTrue(output.speak("hello"))
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        self.assertFalse(self._last_finished()[1][1])
        self.assertEqual(self.engine.frames, [])
        self.assertEqual(self.coordinator.reservations, 1)
        self.assertEqual(self.coordinator.releases, 1)

    def test_synthesizer_exception_is_reported_and_completion_still_fires(self):
        def explode(settings, text):
            raise RuntimeError("piper unavailable")

        output = self._make_output(synthesizer=explode)

        self.assertTrue(output.speak("hello"))
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        event = self._last_finished()
        self.assertFalse(event[1][1])
        self.assertIn("piper unavailable", event[1][2])
        self.assertFalse(output.is_playing())

    def test_synthesis_deadline_is_bounded_and_recorded(self):
        def slow(settings, text):
            self.clock.sleep(10.0)
            return _pcm_wav()

        output = self._make_output(synthesizer=slow, synthesis_timeout=1.0)

        self.assertTrue(output.speak("hello"))
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        event = self._last_finished()
        self.assertFalse(event[1][1])
        self.assertIn("synthesis deadline", event[1][2])
        self.assertEqual(self.engine.frames, [])

    def test_playback_device_failure_is_reported_and_releases_reservations(self):
        self.engine.fail_submit = True
        output = self._make_output()

        self.assertTrue(output.speak("hello"))
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        event = self._last_finished()
        self.assertFalse(event[1][1])
        self.assertIn("playback device disconnected", event[1][2])
        self.assertEqual(self.coordinator.releases, 1)
        self.assertFalse(self.engine.active)

    def test_playback_deadline_is_bounded(self):
        # A 0.4s utterance at 16 kHz with a 0.05s deadline must be cut off.
        output = self._make_output(
            synthesizer=lambda settings, text: _pcm_wav(samples=6400),
            playback_timeout=0.05,
        )

        self.assertTrue(output.speak("hello"))
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        event = self._last_finished()
        self.assertFalse(event[1][1])
        self.assertIn("playback deadline", event[1][2])
        self.assertLess(len(self.engine.frames), 13)

    def test_stale_generation_does_not_emit_a_finished_callback(self):
        gate = threading.Event()

        def first_then_second(settings, text):
            if text == "first":
                gate.wait(timeout=2.0)
            return _pcm_wav(samples=1024)

        output = self._make_output(synthesizer=first_then_second)

        self.assertTrue(output.speak("first"))
        self.assertTrue(_wait_until(lambda: output.health_check()["tts_generating"]))
        self.assertTrue(output.speak("second", priority=1))
        gate.set()
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))

        finished = [event for event in self.callbacks if event[0] == "finished"]
        self.assertEqual(len(finished), 1)
        started = [event for event in self.callbacks if event[0] == "started"]
        self.assertTrue(started)
        self.assertEqual(finished[0][1][0], started[-1][1][0])

    def test_stop_emits_a_single_completion_and_releases_reservations(self):
        gate = threading.Event()

        def blocking(settings, text):
            gate.wait(timeout=2.0)
            return _pcm_wav(samples=1024)

        output = self._make_output(synthesizer=blocking)
        self.assertTrue(output.speak("interrupt me"))
        self.assertTrue(_wait_until(lambda: output.health_check()["tts_generating"]))

        output.stop()
        gate.set()
        self.assertTrue(_wait_until(lambda: output.is_playing() is False))

        finished = [event for event in self.callbacks if event[0] == "finished"]
        self.assertEqual(len(finished), 1)
        self.assertFalse(finished[0][1][1])
        self.assertEqual(self.coordinator.releases, 1)

    def test_health_separates_request_generation_queued_and_audible(self):
        gate = threading.Event()

        def slow_synthesizer(settings, text):
            gate.wait(timeout=2.0)
            self.clock.sleep(0.3)
            return _pcm_wav(samples=3200)

        output = self._make_output(
            synthesizer=slow_synthesizer,
            playback_timeout=5.0,
        )
        self.assertTrue(output.speak("state check"))
        self.assertTrue(_wait_until(lambda: output.health_check()["tts_generating"]))

        health = output.health_check()
        self.assertTrue(health["tts_request_active"])
        self.assertTrue(health["tts_generating"])
        self.assertFalse(health["audio_playback_active"])
        self.assertFalse(health["speaking"])
        gate.set()
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "started" for event in self.callbacks
        )))
        self.assertTrue(output.is_audibly_playing())
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))
        self.assertTrue(output.health_check()["audio_playback_completed"])

    def test_manager_reports_alan_speaking_only_after_playback_starts(self):
        manager, _mic_lock, _recorders = _manager()
        self.assertTrue(manager.start()[0])
        manager._state.set_processing()
        output = self._make_output(
            on_playback_started=lambda request_id: (
                self.callbacks.append(("started", (request_id,), {})),
                manager.on_playback_started(request_id),
            ),
            on_playback_finished=lambda request_id, ok, note: (
                self.callbacks.append(("finished", (request_id, ok, note), {})),
                manager.on_playback_finished(request_id, ok, note),
            ),
        )

        self.assertTrue(output.speak("hello from the real audio path"))
        self.assertEqual(manager.status()["session_state"], "processing")
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "started" for event in self.callbacks
        )))
        self.assertEqual(manager.status()["session_state"], "alan_speaking")
        self.assertTrue(_wait_until(lambda: any(
            event[0] == "finished" for event in self.callbacks
        )))
        self.assertEqual(manager.status()["session_state"], "listening")

    def test_queued_dispatch_does_not_claim_alan_is_speaking(self):
        manager, _mic_lock, _recorders = _manager()
        self.assertTrue(manager.start()[0])
        manager._speak = lambda text: True
        manager._respond = lambda text: True

        manager.handle_line(json.dumps({
            "type": "transcript",
            "text": "what time is it",
        }))

        self.assertEqual(manager.status()["session_state"], "processing")
        self.assertNotEqual(manager.status()["session_state"], "alan_speaking")


if __name__ == "__main__":
    unittest.main()
