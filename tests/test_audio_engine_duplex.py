"""AudioEngine full-duplex tests — Phase 2B-4.

These tests cover output buffer management, playback timeline tracking,
clock drift measurement, and mocked PyAudio stream lifecycle. They do not
require physical audio hardware; PyAudio is mocked where needed.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_engine import AudioEngine, PcmFrame, SessionMode
from alan.audio_coordinator import AudioCoordinator


class TestOutputBuffer(unittest.TestCase):
    """TTS output buffer: submit, retrieve, overflow, underflow."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_submit_output_frame_returns_sequence(self):
        seq = self.engine.submit_output_frame(
            data=b"\x00\x00" * 100,
            sample_rate=16000,
            channels=1,
            sample_width=2,
        )
        self.assertEqual(1, seq)

    def test_output_frames_are_ordered(self):
        seqs = []
        for i in range(5):
            s = self.engine.submit_output_frame(
                data=b"\x00\x00", sample_rate=16000, channels=1,
                sample_width=2,
            )
            seqs.append(s)
        self.assertEqual(list(range(1, 6)), seqs)

    def test_get_output_frame_returns_submitted_data(self):
        self.engine.submit_output_frame(
            data=b"\x01\x02\x03\x04", sample_rate=16000, channels=1,
            sample_width=2,
        )
        chunk = self.engine.get_output_frame(4)
        self.assertEqual(b"\x01\x02\x03\x04", chunk)

    def test_get_output_frame_pads_short_chunk(self):
        self.engine.submit_output_frame(
            data=b"\x01\x02", sample_rate=16000, channels=1, sample_width=2,
        )
        chunk = self.engine.get_output_frame(6)
        self.assertEqual(b"\x01\x02\x00\x00\x00\x00", chunk)

    def test_get_output_frame_truncates_long_chunk(self):
        self.engine.submit_output_frame(
            data=b"\x01\x02\x03\x04\x05\x06", sample_rate=16000,
            channels=1, sample_width=2,
        )
        chunk = self.engine.get_output_frame(4)
        self.assertEqual(b"\x01\x02\x03\x04", chunk)

    def test_get_output_frame_empty_buffer_returns_silence(self):
        chunk = self.engine.get_output_frame(4)
        self.assertEqual(b"\x00\x00\x00\x00", chunk)

    def test_output_buffer_frame_count(self):
        self.assertEqual(0, self.engine.output_buffer_frame_count())
        self.engine.submit_output_frame(
            data=b"\x00\x00", sample_rate=16000, channels=1, sample_width=2,
        )
        self.assertEqual(1, self.engine.output_buffer_frame_count())
        self.engine.get_output_frame(2)
        self.assertEqual(0, self.engine.output_buffer_frame_count())

    def test_clear_output_buffer(self):
        self.engine.submit_output_frame(
            data=b"\x01\x02", sample_rate=16000, channels=1, sample_width=2,
        )
        self.engine.clear_output_buffer()
        self.assertEqual(0, self.engine.output_buffer_frame_count())
        self.assertEqual(0, self.engine.output_buffer_bytes())


class TestPlaybackTimeline(unittest.TestCase):
    """Playback timeline: start time, frames consumed, position estimation."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_no_playback_returns_none(self):
        self.assertIsNone(self.engine.get_playback_position_monotonic())

    def test_register_playback_start_sets_position(self):
        start = time.monotonic()
        self.engine.register_playback_start(start)
        pos = self.engine.get_playback_position_monotonic()
        self.assertIsNotNone(pos)
        # Position should be >= start time (0 frames consumed yet)
        self.assertGreaterEqual(pos, start)

    def test_register_playback_frames_advances_position(self):
        start = time.monotonic()
        self.engine.register_playback_start(start)
        self.engine.register_playback_frames(16000)  # 1 second at 16kHz
        pos = self.engine.get_playback_position_monotonic()
        expected = start + 1.0
        self.assertAlmostEqual(expected, pos, places=3)

    def test_playback_position_is_monotonic(self):
        self.engine.register_playback_start(time.monotonic())
        positions = []
        for _ in range(5):
            self.engine.register_playback_frames(1000)
            positions.append(self.engine.get_playback_position_monotonic())
            time.sleep(0.001)
        for i in range(1, len(positions)):
            self.assertGreaterEqual(positions[i], positions[i - 1])


class TestClockDrift(unittest.TestCase):
    """Clock drift measurement between input and output callbacks."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_insufficient_data_returns_empty(self):
        self.assertEqual({}, self.engine.measure_clock_drift())

    def test_single_sample_returns_empty(self):
        self.engine.record_input_timestamp(time.monotonic())
        self.assertEqual({}, self.engine.measure_clock_drift())

    def test_drift_measurement_with_sufficient_data(self):
        base = time.monotonic()
        # Record input callbacks at ~15.625 Hz (64ms intervals)
        for i in range(20):
            self.engine.record_input_timestamp(base + i * 0.064)
        # Record output callbacks at slightly different rate (simulate drift)
        for i in range(20):
            self.engine.record_output_timestamp(base + i * 0.0641)
        result = self.engine.measure_clock_drift()
        self.assertTrue(result.get("reliable"))
        self.assertIn("drift_ppm", result)
        self.assertIn("drift_ms_per_s", result)
        self.assertIn("input_count", result)
        self.assertIn("output_count", result)
        self.assertEqual(20, result["input_count"])
        self.assertEqual(20, result["output_count"])

    def test_clear_timing(self):
        self.engine.record_input_timestamp(time.monotonic())
        self.engine.record_output_timestamp(time.monotonic())
        self.engine.clear_timing()
        self.assertEqual({}, self.engine.measure_clock_drift())


class TestMockedStreamLifecycle(unittest.TestCase):
    """Mocked PyAudio stream open/close lifecycle."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=False)
    def test_open_mic_stream_when_sidecar_unavailable(self, _mock_ensure_sidecar):
        self.engine.reserve_mic(threading.get_ident())
        result = self.engine.open_mic_stream(lambda *a: None)
        self.assertFalse(result)

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=False)
    def test_open_output_stream_when_sidecar_unavailable(self, _mock_ensure_sidecar):
        self.engine.reserve_tts(threading.get_ident())
        result = self.engine.open_output_stream(lambda *a: None)
        self.assertFalse(result)

    @patch.object(AudioEngine, "_ensure_sidecar", return_value=True)
    def test_open_streams_when_reserved_and_sidecar_available(
        self, _mock_ensure_sidecar
    ):
        # Exclusive mode forbids holding both reservations at once.
        engine = AudioEngine(coordinator=AudioCoordinator())
        engine.start(mode=SessionMode.FULL_DUPLEX)
        self.assertTrue(engine.reserve_mic(threading.get_ident()))
        self.assertTrue(engine.reserve_tts(threading.get_ident()))
        self.assertTrue(engine.open_mic_stream(lambda *a: None))
        self.assertTrue(engine.open_output_stream(lambda *a: None))

    def test_close_streams_when_none_open(self):
        # Should not raise when no streams are open.
        self.engine.close_mic_stream()
        self.engine.close_output_stream()

    def test_stream_status_after_start(self):
        status = self.engine.get_stream_status()
        self.assertEqual("exclusive", status["session_mode"])
        self.assertTrue(status["started"])
        self.assertFalse(status["shutdown"])
        self.assertFalse(status["mic_stream_active"])
        self.assertFalse(status["tts_stream_active"])


class TestFullDuplexMode(unittest.TestCase):
    """Full-duplex mode allows simultaneous mic and TTS ownership."""

    def setUp(self):
        self.engine = AudioEngine()
        self.engine.start(mode="full_duplex")

    def test_mic_and_tts_can_both_own(self):
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_mic(tid))
        self.assertTrue(self.engine.reserve_tts(tid))
        self.assertTrue(self.engine.release_mic(tid))
        self.assertTrue(self.engine.release_tts(tid))

    def test_two_threads_each_own_one_resource(self):
        tid_a = threading.get_ident()
        tid_b = tid_a + 1
        self.assertTrue(self.engine.reserve_mic(tid_a))
        self.assertTrue(self.engine.reserve_tts(tid_b))
        self.assertTrue(self.engine.release_mic(tid_a))
        self.assertTrue(self.engine.release_tts(tid_b))

    def test_can_capture_mic_and_can_play_tts_in_full_duplex(self):
        self.assertTrue(self.engine.can_capture_mic())
        self.assertTrue(self.engine.can_play_tts())

    def test_shutdown_clears_ownership(self):
        tid = threading.get_ident()
        self.engine.reserve_mic(tid)
        self.engine.reserve_tts(tid)
        self.engine.shutdown()
        self.assertIsNone(self.engine.mic_owner())
        self.assertIsNone(self.engine.tts_owner())


class TestSubmissionToReferenceBuffer(unittest.TestCase):
    """TTS PCM frames submitted to reference buffer for AEC."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_submit_frame_stores_pcm_and_metadata(self):
        seq = self.engine.submit_frame(
            data=b"\x01\x02\x03\x04",
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
        )
        self.assertEqual(1, seq)
        frames = self.engine.get_reference_buffer()
        self.assertEqual(1, len(frames))
        self.assertEqual(b"\x01\x02\x03\x04", frames[0].data)
        self.assertEqual(16000, frames[0].sample_rate)
        self.assertEqual(1, frames[0].channels)
        self.assertEqual(2, frames[0].sample_width)

    def test_submit_output_frame_and_get_output_frame_roundtrip(self):
        pcm = b"\x10\x20\x30\x40\x50\x60"
        self.engine.submit_output_frame(
            data=pcm, sample_rate=16000, channels=1, sample_width=2,
        )
        chunk = self.engine.get_output_frame(6)
        self.assertEqual(pcm, chunk)


if __name__ == "__main__":
    unittest.main()
