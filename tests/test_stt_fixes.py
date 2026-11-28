"""Focused regression tests for the STT findings in the 2026-11-28 audit.

These tests are deliberately narrow: each one encodes a single observed flaw
rather than re-testing the whole voice pipeline. They run without a
microphone, without a running sidecar, and without network access.
"""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from alan import voice  # noqa: E402
from alan.audio_engine import AudioEngine, PcmFrame  # noqa: E402
from alan.config import VoiceSettings  # noqa: E402
import whisper_recorder as recorder  # noqa: E402


class RecorderFinalDrainTests(unittest.TestCase):
    """H2: a fixed five second drain truncates slow models."""

    def test_slow_model_gets_a_long_enough_final_drain(self):
        timeout = recorder.final_drain_timeout("small.pt")
        # Evidence in the audit: small.pt needed ~12.8 s for 4 s of speech.
        self.assertGreaterEqual(timeout, 15.0)

    def test_drain_timeout_is_configurable(self):
        self.assertEqual(9.0, recorder.final_drain_timeout("tiny.en.pt", 9.0))


class RecorderCancelTests(unittest.TestCase):
    """M10: Cancel must override an earlier Stop."""

    def test_cancel_overrides_stop(self):
        self.assertEqual("cancel", recorder.control_mode("stop", "cancel"))

    def test_stop_is_kept_when_no_new_request(self):
        self.assertEqual("stop", recorder.control_mode("stop", ""))

    def test_new_stop_does_not_erase_cancel(self):
        self.assertEqual("cancel", recorder.control_mode("cancel", "stop"))


class RecorderSpeechGateTests(unittest.TestCase):
    """M11: peak-only gating drops quiet speech and admits loud noise."""

    def test_quiet_but_sustained_speech_is_speech(self):
        self.assertTrue(
            recorder.is_speech(peak=420, rms=180.0, dc=0.0, threshold=500)
        )

    def test_single_clipped_spike_is_not_speech(self):
        self.assertFalse(
            recorder.is_speech(peak=32767, rms=3.0, dc=31000.0, threshold=500)
        )

    def test_silence_is_not_speech(self):
        self.assertFalse(recorder.is_speech(peak=12, rms=2.0, dc=0.0, threshold=500))


class RecorderApiKeyTests(unittest.TestCase):
    """L4: an API key must not be exposed in a subprocess argv."""

    def test_api_key_is_not_a_command_line_argument(self):
        settings = voice.FakeVoiceSettings() if hasattr(voice, "FakeVoiceSettings") else None
        del settings
        args = recorder.parse_args([])
        self.assertFalse(hasattr(args, "api_key"))
        with mock.patch.dict(os.environ, {"WF_API_KEY": "unused-placeholder"}):
            self.assertEqual("unused-placeholder", recorder.api_key_from_env())


class RecorderProcessApiKeyTests(unittest.TestCase):
    """L4: the Neon recorder path must not leak a key through argv."""

    def test_api_key_is_passed_only_through_the_child_environment(self):
        key = "placeholder-not-a-real-key"
        settings = VoiceSettings(api_key=key)
        process = mock.Mock()
        process.communicate.return_value = ("", "")
        process.returncode = 0
        popen = mock.Mock(return_value=process)

        voice.listen_via_recorder(settings, popen=popen)

        args, kwargs = popen.call_args
        self.assertNotIn("--api-key", args[0])
        self.assertNotIn(key, args[0])
        self.assertEqual(kwargs["env"]["WF_API_KEY"], key)


class EngineTransportTests(unittest.TestCase):
    """H1/H5/M12/L1: the engine STT transport returns real finals."""

    def test_partials_are_ignored_and_finals_accumulate(self):
        messages = [
            {"is_partial": True, "data": {"text": "DRAFT"}},
            {"is_partial": False, "data": {"text": "hello"}},
            {"is_partial": True, "data": {"text": "hello world"}},
            {"is_partial": False, "data": {"text": "world"}},
        ]
        self.assertEqual("hello world", voice.stt_final_text(messages))

    def test_api_key_header_is_passed_to_websocket(self):
        captured = {}

        class FakeWS:
            def __init__(self, *a, **kw):
                captured.update(kw)

            def connect(self):
                return True

            def send_text(self, text):
                captured.setdefault("texts", []).append(text)

            def send_binary(self, data):
                pass

            def close(self):
                pass

            def is_connected(self):
                return True

        settings = _settings(api_key="placeholder-not-a-real-key")
        engine = _engine()
        with mock.patch("alan.audio_ws_client.WebSocketClient", FakeWS):
            voice._whisper_transport(settings, engine)
        self.assertIn("X-Api-Key: placeholder-not-a-real-key", captured.get("headers", []))

    def test_prompt_is_in_the_start_frame(self):
        captured = {}

        class FakeWS:
            def __init__(self, *a, **kw):
                captured.update(kw)

            def connect(self):
                return True

            def send_text(self, text):
                captured.setdefault("texts", []).append(json.loads(text))

            def send_binary(self, data):
                pass

            def close(self):
                pass

            def is_connected(self):
                return True

        settings = _settings(prompt="Alan, Neon, Whisper")
        engine = _engine()
        with mock.patch("alan.audio_ws_client.WebSocketClient", FakeWS):
            voice._whisper_transport(settings, engine)
        self.assertEqual("Alan, Neon, Whisper", captured["texts"][0].get("prompt"))


class _Settings:
    def __init__(self, **overrides):
        values = dict(
            base_url="http://127.0.0.1:8181",
            model="tiny.en.pt",
            language="",
            prompt="",
            api_key="",
            threshold=500,
            silence_ms=1200,
            max_seconds=0.01,
            no_speech_seconds=0.0,
            timeout=1.0,
        )
        values.update(overrides)
        self.__dict__.update(values)


def _settings(**overrides):
    return _Settings(**overrides)


def _engine():
    engine = mock.Mock()
    engine._frames_per_buffer = 1024
    engine._sample_rate = 16000
    engine.get_mic_capture_frame.return_value = None
    return engine


class CaptureBufferTests(unittest.TestCase):
    """H3/L5: deque, accounting and waits share one lock."""

    def test_frame_duration_is_derived_from_pcm(self):
        frame = PcmFrame(
            data=b"\x00" * 3200,  # 1600 samples at 16 kHz
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=0.0,
            sequence=1,
        )
        self.assertAlmostEqual(0.1, frame.duration_seconds)

    def test_popping_a_frame_releases_its_buffer_seconds(self):
        engine = AudioEngine()
        sample = b"\x00" * 3200
        engine._handle_capture_frame(sample)
        engine._handle_capture_frame(sample)
        self.assertAlmostEqual(0.2, engine.capture_stats()["capture_buffer_seconds"])
        frame = engine.get_mic_capture_frame()
        self.assertIsNotNone(frame)
        self.assertAlmostEqual(0.1, engine.capture_stats()["capture_buffer_seconds"])
        engine.get_mic_capture_frame()
        self.assertAlmostEqual(0.0, engine.capture_stats()["capture_buffer_seconds"])


class CrossProcessLockTests(unittest.TestCase):
    """H7: the mutex must be held, not merely recorded as a boolean."""

    def test_second_process_cannot_acquire_the_same_mutex(self):
        class FakeMutex:
            def __init__(self):
                self.held = False

            def acquire(self, timeout_ms=0):
                if self.held:
                    return False
                self.held = True
                return True

            def release(self):
                if not self.held:
                    return False
                self.held = False
                return True

        shared = FakeMutex()
        first = AudioEngine()
        second = AudioEngine()
        first._cross_mutex = shared
        second._cross_mutex = shared
        self.assertTrue(first.acquire_cross_process_lock())
        self.assertFalse(second.acquire_cross_process_lock())
        self.assertTrue(first.release_cross_process_lock())
        self.assertTrue(second.acquire_cross_process_lock())


class ReservationTests(unittest.TestCase):
    """H8: a reservation is false when the physical mic cannot be opened."""

    def _engine(self, reply):
        engine = AudioEngine()
        engine.start()
        engine._send_control = mock.Mock(return_value=reply)
        return engine

    def test_require_sidecar_fails_when_sidecar_is_unreachable(self):
        engine = self._engine(None)
        self.assertFalse(engine.reserve_mic(101, require_sidecar=True))
        self.assertIsNone(engine.mic_owner())

    def test_require_sidecar_rejects_an_error_reply(self):
        engine = self._engine({"type": "error", "code": "device_busy"})
        self.assertFalse(engine.reserve_mic(101, require_sidecar=True))

    def test_default_reservation_keeps_the_legacy_logical_behaviour(self):
        engine = self._engine(None)
        self.assertTrue(engine.reserve_mic(101))
        self.assertEqual(101, engine.mic_owner())


class PlaybackTimelineTests(unittest.TestCase):
    """M13: AEC timestamps come from sidecar playback events."""

    def test_sidecar_events_drive_the_audible_position(self):
        engine = AudioEngine()
        engine._apply_sidecar_state({
            "type": "playback.started",
            "session_id": "pb",
            "started_monotonic": 100.0,
        })
        self.assertAlmostEqual(100.0, engine.get_playback_position_monotonic())
        engine._apply_sidecar_state({
            "type": "playback.progress",
            "frames_delta": 1600,  # 0.1 s at 16 kHz
        })
        self.assertAlmostEqual(100.1, engine.get_playback_position_monotonic())
        engine._apply_sidecar_state({"type": "playback.stopped"})
        self.assertIsNone(engine.get_playback_position_monotonic())


class InputDeviceValidationTests(unittest.TestCase):
    """M14: a stale device index must not silently record silence."""

    class FakeAudio:
        def get_default_input_device_info(self):
            return {"index": 3}

        def get_device_count(self):
            return 9

        def get_device_info_by_index(self, index):
            return {"maxInputChannels": 2 if index in (3, 8) else 0}

    def test_valid_configured_input_is_kept(self):
        index, warning = recorder.resolve_input_device(self.FakeAudio(), 8)
        self.assertEqual(8, index)
        self.assertEqual("", warning)

    def test_missing_configured_input_falls_back_with_a_warning(self):
        index, warning = recorder.resolve_input_device(self.FakeAudio(), 77)
        self.assertEqual(3, index)
        self.assertIn("device 77 is unavailable", warning)


class ExistingScriptReferenceTests(unittest.TestCase):
    """M15: recovery instructions must name scripts that actually exist."""

    def test_stt_docs_and_errors_name_only_existing_scripts(self):
        root = Path(__file__).resolve().parents[1]
        scripts = {path.name for path in (root / "scripts").glob("*.ps1")}
        files = (
            root / "docs" / "integrations" / "whisper.md",
            root / "src" / "alan" / "voice.py",
            root / "src" / "alan" / "config.py",
            root / "src" / "whisper_recorder.py",
        )
        for path in files:
            text = path.read_text(encoding="utf-8", errors="replace")
            for reference in re.findall(r"scripts\\[A-Za-z0-9_-]+\.ps1", text):
                name = reference.split("\\")[-1]
                self.assertIn(name, scripts, f"{path.name} references {reference}")


class WhisperServeModelTests(unittest.TestCase):
    """The sidecar's preloaded model must follow config\\settings.toml."""

    def test_whisper_serve_exports_configured_model_before_start(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "scripts" / "whisper-serve.ps1").read_text(
            encoding="utf-8", errors="replace"
        )
        assignment = "$env:WF_MODEL ="
        start = "$proc = [System.Diagnostics.Process]::Start($startInfo)"
        self.assertIn("settings.toml", text)
        self.assertIn(assignment, text)
        self.assertLess(text.index(assignment), text.index(start))

    def test_whisper_serve_waits_for_its_own_listener(self):
        root = Path(__file__).resolve().parents[1]
        text = (root / "scripts" / "whisper-serve.ps1").read_text(
            encoding="utf-8", errors="replace"
        )
        self.assertIn("function Get-ListeningPids", text)
        self.assertIn("[int]::TryParse", text)
        self.assertIn("currentPids[0] -eq [int]$proc.Id", text)


if __name__ == "__main__":
    unittest.main()
