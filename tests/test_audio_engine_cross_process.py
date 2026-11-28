"""Phase 2B-5 tests: cross-process ownership, mic capture, whisper transport.

These tests use mocks for PyAudio and websocket-client since neither is
available in the main .venv environment. All tests are mocked/logic-only;
no physical hardware is required.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_engine import AudioEngine, CrossProcessMutex, PcmFrame, SessionMode
from alan.audio_coordinator import AudioCoordinator


class TestCrossProcessMutex(unittest.TestCase):
    """Windows named mutex for cross-process audio ownership."""

    def test_mutex_create_and_release(self):
        m = CrossProcessMutex(name="AlanTestMutexUnique")
        self.assertFalse(m.owned)
        ok = m.acquire(timeout_ms=1000)
        self.assertTrue(ok)
        self.assertTrue(m.owned)
        ok = m.release()
        self.assertTrue(ok)
        self.assertFalse(m.owned)

    def test_mutex_release_without_acquire(self):
        m = CrossProcessMutex(name="AlanTestMutexUnique2")
        self.assertFalse(m.release())

    def test_mutex_context_manager(self):
        m = CrossProcessMutex(name="AlanTestMutexUnique3")
        with m:
            self.assertTrue(m.owned)
        self.assertFalse(m.owned)

    def test_mutex_double_acquire_is_noop(self):
        m = CrossProcessMutex(name="AlanTestMutexUnique4")
        self.assertTrue(m.acquire(timeout_ms=1000))
        self.assertTrue(m.acquire(timeout_ms=1000))  # already owned
        self.assertTrue(m.release())
        self.assertFalse(m.owned)


class TestEngineCrossProcessLock(unittest.TestCase):
    """AudioEngine cross-process lock integration."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_acquire_and_release_cross_process_lock(self):
        self.assertFalse(self.engine.cross_process_locked)
        ok = self.engine.acquire_cross_process_lock()
        self.assertTrue(ok)
        self.assertTrue(self.engine.cross_process_locked)
        ok = self.engine.release_cross_process_lock()
        self.assertTrue(ok)
        self.assertFalse(self.engine.cross_process_locked)

    def test_double_across_process_acquire_is_noop(self):
        self.assertTrue(self.engine.acquire_cross_process_lock())
        self.assertTrue(self.engine.acquire_cross_process_lock())
        self.assertTrue(self.engine.release_cross_process_lock())
        self.assertFalse(self.engine.cross_process_locked)

    def test_shutdown_releases_cross_process_lock(self):
        self.engine.acquire_cross_process_lock()
        self.engine.shutdown()
        self.assertFalse(self.engine.cross_process_locked)


class TestEngineMicCapture(unittest.TestCase):
    """AudioEngine microphone capture start/stop and frame transport."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=False)
    def test_start_mic_capture_without_sidecar(self, _mock_ensure_sidecar):
        # The sidecar owns the physical device in the main process, so no
        # sidecar means no capture even when the logical reservation succeeds.
        self.engine.reserve_mic(threading.get_ident())
        result = self.engine.start_mic_capture(lambda *a: None)
        self.assertFalse(result)

    def test_start_mic_capture_without_reservation(self):
        result = self.engine.start_mic_capture(lambda *a: None)
        self.assertFalse(result)

    def test_stop_mic_capture_without_start(self):
        # Should not raise when no capture was started.
        self.engine.stop_mic_capture()

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=False)
    def test_open_mic_stream_without_sidecar(self, _mock_ensure_sidecar):
        self.engine.reserve_mic(threading.get_ident())
        result = self.engine.open_mic_stream(lambda *a: None)
        self.assertFalse(result)

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=True)
    def test_open_mic_stream_without_reservation(self, _mock_ensure_sidecar):
        result = self.engine.open_mic_stream(lambda *a: None)
        self.assertFalse(result)

    def test_close_mic_stream_without_open(self):
        # Should not raise when no stream is open.
        self.engine.close_mic_stream()

    def test_submit_and_get_mic_capture_frame(self):
        frame = self.engine.submit_mic_capture_frame(
            data=b"\x01\x02\x03\x04",
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
        )
        self.assertEqual(1, frame)
        # get_mic_capture_frame with timeout=0 returns immediately if a
        # frame is pending (submit_mic_capture_frame stores it as pending).
        got = self.engine.get_mic_capture_frame(timeout=0.0)
        self.assertIsNotNone(got)
        self.assertEqual(b"\x01\x02\x03\x04", got.data)

    def test_get_mic_capture_frame_timeout_when_empty(self):
        got = self.engine.get_mic_capture_frame(timeout=0.0)
        self.assertIsNone(got)

    def test_mic_capture_stats(self):
        stats = self.engine.mic_capture_stats()
        self.assertIn("mic_frames_captured", stats)
        self.assertIn("mic_frames_dropped", stats)
        self.assertIn("output_frames_submitted", stats)
        self.assertIn("output_frames_dropped", stats)
        self.assertEqual(0, stats["mic_frames_captured"])
        self.assertEqual(0, stats["mic_frames_dropped"])

    def test_mic_capture_frame_sequence_numbers(self):
        seqs = []
        for i in range(5):
            s = self.engine.submit_mic_capture_frame(
                data=b"\x00\x00",
                sample_rate=16000,
                channels=1,
                sample_width=2,
                capture_time_monotonic=time.monotonic(),
            )
            seqs.append(s)
        self.assertEqual(list(range(1, 6)), seqs)

    def test_mic_capture_frame_timestamps(self):
        t1 = time.monotonic()
        self.engine.submit_mic_capture_frame(
            data=b"\x00\x00", sample_rate=16000, channels=1, sample_width=2,
            capture_time_monotonic=t1,
        )
        got = self.engine.get_mic_capture_frame(timeout=0.0)
        self.assertIsNotNone(got)
        self.assertEqual(t1, got.capture_time_monotonic)


class TestEngineSimultaneousCapturePlayback(unittest.TestCase):
    """Full-duplex: simultaneous mic capture and TTS output."""

    def setUp(self):
        self.engine = AudioEngine()
        self.engine.start(mode="full_duplex")

    def test_mic_and_output_streams_can_both_open(self):
        # Both open_mic_stream and open_output_stream return False without
        # PyAudio, but the reservations should succeed in full-duplex mode.
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_mic(tid))
        self.assertTrue(self.engine.reserve_tts(tid))
        self.assertTrue(self.engine.can_capture_mic())
        self.assertTrue(self.engine.can_play_tts())

    def test_output_frame_submission_and_retrieval(self):
        self.engine.reserve_tts(threading.get_ident())
        seq = self.engine.submit_output_frame(
            data=b"\x10\x20\x30\x40",
            sample_rate=16000,
            channels=1,
            sample_width=2,
        )
        self.assertEqual(1, seq)
        chunk = self.engine.get_output_frame(4)
        self.assertEqual(b"\x10\x20\x30\x40", chunk)

    def test_playback_timeline_in_full_duplex(self):
        self.engine.reserve_tts(threading.get_ident())
        start = time.monotonic()
        self.engine.register_playback_start(start)
        self.engine.register_playback_frames(16000)  # 1 second at 16kHz
        pos = self.engine.get_playback_position_monotonic()
        self.assertAlmostEqual(start + 1.0, pos, places=3)


class TestEngineStreamStatus(unittest.TestCase):
    """AudioEngine diagnostics and status reporting."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_stream_status_fields(self):
        status = self.engine.get_stream_status()
        self.assertIn("session_mode", status)
        self.assertIn("started", status)
        self.assertIn("shutdown", status)
        self.assertIn("mic_stream_active", status)
        self.assertIn("tts_stream_active", status)
        self.assertIn("sample_rate", status)
        self.assertIn("frames_per_buffer", status)
        self.assertEqual("exclusive", status["session_mode"])
        self.assertTrue(status["started"])
        self.assertEqual(16000, status["sample_rate"])

    def test_timing_status_fields(self):
        status = self.engine.get_timing_status()
        self.assertIn("input_callback_count", status)
        self.assertIn("output_callback_count", status)
        self.assertIn("drift", status)

    def test_measure_clock_drift_insufficient_data(self):
        self.assertEqual({}, self.engine.measure_clock_drift())

    def test_record_and_measure_drift(self):
        base = time.monotonic()
        for i in range(20):
            self.engine.record_input_timestamp(base + i * 0.064)
        for i in range(20):
            self.engine.record_output_timestamp(base + i * 0.0641)
        result = self.engine.measure_clock_drift()
        self.assertTrue(result.get("reliable"))
        self.assertIn("drift_ppm", result)
        self.assertIn("drift_ms_per_s", result)


class TestPlaybackSampleRate(unittest.TestCase):
    """Microphone capture stays at 16 kHz; Piper playback stays at 22.05 kHz.

    Downsampling Piper's 22.05 kHz output to the microphone rate discards
    everything above 8 kHz and makes the voice sound like a band-limited radio.
    The two directions must therefore own independent rates.
    """

    def test_capture_and_playback_rates_are_independent(self):
        engine = AudioEngine(sample_rate=16000, playback_sample_rate=22050)
        self.assertEqual(16000, engine._sample_rate)
        self.assertEqual(22050, engine._playback_sample_rate)

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=True)
    @patch.object(AudioEngine, "_send_control")
    def test_reserve_tts_opens_speaker_at_playback_rate(
        self, send_control, _ensure_sidecar
    ):
        send_control.return_value = {
            "type": "playback.started",
            "session_id": "playback-1",
        }
        engine = AudioEngine(sample_rate=16000, playback_sample_rate=22050)
        engine.start()
        self.assertTrue(engine.reserve_tts(threading.get_ident()))

        starts = [
            call.args[0]
            for call in send_control.call_args_list
            if call.args[0].get("type") == "playback.start"
        ]
        self.assertEqual(1, len(starts))
        self.assertEqual(22050, starts[0]["sample_rate"])
        self.assertEqual(16000, engine._sample_rate)

    def test_playback_timeline_uses_playback_rate(self):
        engine = AudioEngine(sample_rate=16000, playback_sample_rate=22050)
        engine.register_playback_start(100.0)
        engine.register_playback_frames(22050)

        self.assertAlmostEqual(101.0, engine.get_playback_position_monotonic())


if __name__ == "__main__":
    unittest.main()
