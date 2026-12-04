"""Neon-only TTS integration tests with a fake audio sidecar.

These tests do not synthesize speech, open a sound device, or call a real TTS
sidecar. What they *do* verify is the Neon adapter's playback lifecycle: it
opens a real playback reservation, submits actual PCM bytes, releases the
reservation, cancels playback on stop, and refuses to claim success when the
sidecar never opened a speaker session.
"""
from __future__ import annotations

import io
import json
import sys
import threading
import time
import unittest
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from alan.config import VoiceSettings  # noqa: E402
from alan.desktop import neon_server as ns  # noqa: E402
from alan.desktop.neon_server import NeonHandler  # noqa: E402
from alan.desktop.neon_speech import NeonSpeechOutput  # noqa: E402
from alan.speech_output import SpeechOutput  # noqa: E402


def _wav_bytes(samples: int = 4096, rate: int = 16000) -> bytes:
    """A valid mono 16-bit WAV with deterministic, non-silent PCM."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(array("h", [1200] * samples).tobytes())
    return buf.getvalue()


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class FakeCoordinator:
    """Minimal AudioCoordinator stand-in with one logical TTS owner."""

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

    def release_tts(self, token):
        with self._lock:
            if token is self._owner:
                self._owner = None
                self.releases += 1
                return True
            return False


class FakeAudioEngine:
    """Records the sidecar control frames and PCM frames Neon submits."""

    def __init__(self, *, connected: bool = True, connect_ok: bool | None = None,
                 ack_reserve: bool = True, blocking_sleep: bool = False,
                 playback_sample_rate: int = 16000):
        self._sample_rate = 16000
        self._playback_sample_rate = playback_sample_rate
        self._frames_per_buffer = 512
        self.connected = connected
        self.connect_ok = connected if connect_ok is None else connect_ok
        self.connect_attempts = 0
        self.ack_reserve = ack_reserve
        self.control_messages = []
        self.output_frames = []
        self.reference_frames = []
        self.playback_active = False
        self.playback_session_id = None
        self.playback_start = None
        self._lock = threading.RLock()
        self.sleep_release = threading.Event()
        self.blocking_sleep = blocking_sleep
        self.finished = threading.Event()

    def sidecar_connected(self) -> bool:
        return self.connected

    def connect(self) -> bool:
        """Mirror AudioEngine.connect(): a lazy, one-shot sidecar handshake."""
        self.connect_attempts += 1
        if self.connect_ok:
            self.connected = True
            return True
        return False

    def reserve_tts(self, thread_id=None) -> bool:
        with self._lock:
            self.control_messages.append({
                "type": "playback.start",
                "sample_rate": self._playback_sample_rate,
                "channels": 1,
                "frames_per_buffer": self._frames_per_buffer,
            })
            if self.ack_reserve:
                self.playback_active = True
                self.playback_session_id = "session-1"
            return True

    def release_tts(self, thread_id=None) -> bool:
        with self._lock:
            self.control_messages.append({"type": "playback.stop"})
            self.playback_active = False
            self.playback_session_id = None
            self.sleep_release.set()
            self.finished.set()
            return True

    def cancel_playback(self) -> bool:
        with self._lock:
            was_active = self.playback_active
            self.control_messages.append({"type": "playback.stop"})
            self.playback_active = False
            self.playback_session_id = None
            self.sleep_release.set()
            return was_active

    def submit_output_frame(self, data, *, sample_rate, channels,
                            sample_width, submit_time_monotonic=None):
        with self._lock:
            self.output_frames.append(bytes(data))

    def submit_frame(self, data, *, sample_rate, channels, sample_width,
                     capture_time_monotonic=None):
        with self._lock:
            self.reference_frames.append(bytes(data))

    def register_playback_start(self, start_time_monotonic):
        self.playback_start = start_time_monotonic

    def get_stream_status(self) -> dict:
        with self._lock:
            return {
                "tts_stream_active": self.playback_active,
                "playback_session_id": self.playback_session_id,
            }

    def get_playback_status(self) -> dict:
        with self._lock:
            return {"playback_active": self.playback_active}

    def sleep(self, _duration):
        if self.blocking_sleep:
            self.sleep_release.wait(timeout=2.0)
        else:
            time.sleep(0)


class NeonSpeechLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.settings = VoiceSettings(
            enabled=True,
            tts_enabled=True,
            tts_play=True,
            tts_base_url="http://127.0.0.1:8182",
        )
        self.coordinator = FakeCoordinator()
        self.engine = FakeAudioEngine()
        self.output = None

    def tearDown(self):
        if self.output is not None:
            self.output.stop()

    def _make_output(self, *, engine=None, ready_ok=True, blocking_sleep=False):
        engine = engine or self.engine
        engine.blocking_sleep = blocking_sleep
        output = NeonSpeechOutput(
            self.settings,
            coordinator=self.coordinator,
            engine=engine,
            synthesizer=lambda settings, text: _wav_bytes(),
            ready_check=lambda settings: (
                (True, "ready on http://127.0.0.1:8182/ready")
                if ready_ok else (False, "TTS sidecar not reachable")
            ),
            sleep=engine.sleep,
        )
        self.output = output
        return output

    def _isinstance_speech_output(self):
        self.assertIsInstance(self.output, SpeechOutput)

    def test_health_reports_queue_wait_and_speech_start_latency(self):
        output = self._make_output()
        self.assertTrue(output.speak("timed greeting"))
        self.assertTrue(_wait_for(self.engine.finished.is_set))

        health = output.health_check()
        self.assertIn("last_queue_wait_ms", health)
        self.assertIn("last_speech_start_ms", health)
        self.assertGreaterEqual(health["last_queue_wait_ms"], 0.0)
        self.assertGreaterEqual(health["last_speech_start_ms"], 0.0)

    def test_speak_opens_reservation_submits_pcm_and_releases_it(self):
        output = self._make_output()
        self._isinstance_speech_output()

        self.assertTrue(output.speak("hello from neon"))
        self.assertTrue(_wait_for(self.engine.finished.is_set))

        types = [message["type"] for message in self.engine.control_messages]
        self.assertIn("playback.start", types)
        self.assertIn("playback.stop", types)
        self.assertTrue(self.engine.output_frames, "no PCM was submitted to the sidecar")
        self.assertTrue(
            all(frame for frame in self.engine.output_frames),
            "an empty PCM frame was submitted",
        )
        self.assertEqual(len(b"".join(self.engine.output_frames)), 4096 * 2)
        self.assertTrue(self.engine.reference_frames)
        self.assertEqual(self.coordinator.reservations, 1)
        self.assertEqual(self.coordinator.releases, 1)
        self.assertFalse(output.is_playing())

        health = output.health_check()
        self.assertTrue(health["ok"])
        self.assertTrue(health["playback_ok"])
        self.assertFalse(health["audible"])

    def test_native_piper_wav_is_not_resampled_for_speaker(self):
        engine = FakeAudioEngine(playback_sample_rate=22050)
        output = NeonSpeechOutput(
            self.settings,
            coordinator=self.coordinator,
            engine=engine,
            synthesizer=lambda settings, text: _wav_bytes(rate=22050),
            ready_check=lambda settings: (True, "ready"),
            sleep=engine.sleep,
        )
        self.output = output

        self.assertTrue(output.speak("native rate matters"))
        self.assertTrue(_wait_for(engine.finished.is_set))

        starts = [
            message
            for message in engine.control_messages
            if message["type"] == "playback.start"
        ]
        self.assertEqual(22050, starts[0]["sample_rate"])
        self.assertEqual(4096 * 2, len(b"".join(engine.output_frames)))
        self.assertEqual(4096 * 2, len(b"".join(engine.reference_frames)))

    def test_stop_cancels_the_real_playback_session(self):
        output = self._make_output(blocking_sleep=True)
        self.assertTrue(output.speak("this reply is long enough to interrupt"))
        self.assertTrue(_wait_for(lambda: bool(self.engine.output_frames)))
        self.assertTrue(self.engine.playback_active)
        self.assertTrue(output.is_audibly_playing())

        output.stop()

        self.assertFalse(self.engine.playback_active)
        self.assertNotIn("session-1", str(self.engine.playback_session_id))
        self.assertTrue(any(
            message["type"] == "playback.stop"
            for message in self.engine.control_messages
        ))
        self.assertFalse(output.is_playing())
        self.assertFalse(output.is_audibly_playing())

        frames_after_stop = len(self.engine.output_frames)
        time.sleep(0.05)
        self.assertEqual(len(self.engine.output_frames), frames_after_stop)

    def test_unhealthy_tts_is_refused_before_any_playback(self):
        output = self._make_output(ready_ok=False)

        self.assertFalse(output.speak("nobody can hear this"))
        self.assertEqual(self.engine.control_messages, [])
        self.assertEqual(self.engine.output_frames, [])
        self.assertFalse(output.is_playing())
        self.assertIn("not reachable", output.health_check()["note"])

    def test_unreachable_audio_sidecar_is_refused(self):
        engine = FakeAudioEngine(connected=False)
        output = self._make_output(engine=engine)

        self.assertFalse(output.speak("also silent"))
        self.assertEqual(engine.control_messages, [])
        self.assertEqual(engine.output_frames, [])
        self.assertFalse(output.health_check()["ok"])

    def test_lazy_audio_engine_is_connected_before_speak_is_refused(self):
        # AudioEngine.start() never opens the WebSocket eagerly.  A healthy
        # sidecar must be connected on first status/speak, not assumed absent.
        engine = FakeAudioEngine(connected=False, connect_ok=True)
        output = self._make_output(engine=engine)

        self.assertTrue(output.health_check()["ok"])
        self.assertEqual(engine.connect_attempts, 1)
        self.assertTrue(output.speak("connect before refusing"))
        self.assertTrue(_wait_for(engine.finished.is_set))
        self.assertIn("playback.start", [
            message["type"] for message in engine.control_messages
        ])
        self.assertTrue(engine.output_frames)

    def test_reservation_without_playback_start_is_not_reported_as_playing(self):
        engine = FakeAudioEngine(ack_reserve=False)
        output = self._make_output(engine=engine)

        # speak() accepts into the queue, but the dispatch worker must refuse
        # to play when the sidecar never confirmed playback.start.
        self.assertTrue(output.speak("do not fake success"))
        self.assertTrue(_wait_for(lambda: not output.is_playing()))
        self.assertEqual(engine.output_frames, [])
        self.assertIn(
            "playback.start", output.health_check()["last_error"]
        )

    def test_cached_health_never_hides_live_speaking(self):
        output = self._make_output(blocking_sleep=True)
        self.assertTrue(output.health_check()["ok"])

        self.assertTrue(output.speak("check the live state"))
        self.assertTrue(_wait_for(lambda: output.is_audibly_playing()))

        # health_check() is allowed to cache the /ready probe, but it must not
        # cache the queue/playback state that drives the Stop button.
        health = output.health_check()
        self.assertTrue(health["audible"])
        self.assertTrue(health["speaking"])
        self.assertTrue(health["in_progress"])


class _FakeHandler:
    def __init__(self, path: str, body: bytes = b""):
        self.path = path
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.headers = {"Content-Length": str(len(body))}
        self.status = None

    def send_response(self, code, *_args):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def body_json(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class NeonTtsEndpointTest(unittest.TestCase):
    def setUp(self):
        self.engine = FakeAudioEngine()
        self.speech = mock.Mock()
        self.speech.health_check.return_value = {
            "ok": True,
            "enabled": True,
            "playable": True,
            "in_progress": False,
            "queue_size": 0,
            "audible": False,
            "note": "ready",
            "last_error": "",
            "engine": "http://127.0.0.1:8182",
            "last_queue_wait_ms": 12.5,
            "last_speech_start_ms": 345.0,
        }
        self.speech.is_playing.return_value = False
        patchers = [
            mock.patch.object(ns, "speech_output", self.speech),
            mock.patch.object(NeonHandler, "speech_output", self.speech),
            mock.patch.object(ns, "audio_engine", self.engine),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_get_tts_status_reports_real_adapter_and_sidecar(self):
        self.engine.playback_active = True
        self.engine.playback_session_id = "session-1"
        handler = _FakeHandler("/api/tts/status")
        NeonHandler.do_GET(handler)

        self.assertEqual(handler.status, 200)
        payload = handler.body_json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["sidecar_connected"])
        self.assertTrue(payload["playback_active"])
        self.assertFalse(payload["speaking"])
        self.assertEqual(payload["last_queue_wait_ms"], 12.5)
        self.assertEqual(payload["last_speech_start_ms"], 345.0)

    def test_post_tts_stop_calls_the_adapter(self):
        handler = _FakeHandler("/api/tts/stop", b"{}")
        NeonHandler.do_POST(handler)

        self.assertEqual(handler.status, 200)
        self.speech.stop.assert_called_once_with()
        self.assertTrue(handler.body_json()["ok"])

    def test_voice_status_fail_closed_when_speaker_state_is_unknown(self):
        self.speech.is_playing.side_effect = RuntimeError("state unreadable")
        settings = SimpleNamespace(voice=VoiceSettings(enabled=True))
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch("alan.voice.ready", return_value=(False, "not reachable")),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        handler = _FakeHandler("/api/voice/status")
        NeonHandler.do_GET(handler)

        payload = handler.body_json()
        # The health probe is healthy here; the *state read* is not.  Those
        # are independent: an unknown speaker state must still block the mic.
        self.assertTrue(payload["speaking"])
        self.assertTrue(payload["tts_speaking"])
        self.assertTrue(payload["tts"]["ok"])

    def test_voice_status_carries_the_tts_payload_for_the_ui(self):
        settings = SimpleNamespace(voice=VoiceSettings(enabled=True))
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch("alan.voice.ready", return_value=(False, "not reachable")),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        handler = _FakeHandler("/api/voice/status")
        NeonHandler.do_GET(handler)

        payload = handler.body_json()
        self.assertIn("tts", payload)
        self.assertTrue(payload["tts"]["ok"])
        self.assertFalse(payload["tts"]["speaking"])

    def test_voice_status_marks_degraded_tts_for_the_ui(self):
        self.speech.health_check.return_value.update({
            "ok": False,
            "note": "TTS sidecar not reachable",
        })
        settings = SimpleNamespace(voice=VoiceSettings(enabled=True))
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch("alan.voice.ready", return_value=(False, "not reachable")),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        handler = _FakeHandler("/api/voice/status")
        NeonHandler.do_GET(handler)

        payload = handler.body_json()
        self.assertTrue(payload["tts_degraded"])
        self.assertFalse(payload["tts"]["ok"])
        self.assertEqual(payload["tts"]["note"], "TTS sidecar not reachable")


class NeonUiTtsControlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (
            ROOT / "src" / "alan" / "desktop" / "resources" / "neon" / "index.html"
        ).read_text(encoding="utf-8")

    def test_stop_control_and_degraded_status_are_wired(self):
        self.assertIn('id="ttsStatus"', self.html)
        self.assertIn('id="ttsStopBtn"', self.html)
        self.assertIn('"/api/tts/stop"', self.html)
        self.assertIn("function setTtsStatus", self.html)
        self.assertIn("Voice degraded:", self.html)


if __name__ == "__main__":
    unittest.main()
