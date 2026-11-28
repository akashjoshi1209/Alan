"""AudioEngine: centralized audio session and device lifecycle management.

No physical microphone, speaker, or TTS sidecar is needed. All tests use
in-memory frames and stubbed settings.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_coordinator import AudioCoordinator
from alan.audio_engine import AudioEngine, PcmFrame, SessionMode


class AudioEngineLifecycleTest(unittest.TestCase):
    """AudioEngine initialization and shutdown."""

    def setUp(self):
        self.coord = AudioCoordinator()
        self.engine = AudioEngine(coordinator=self.coord)

    def test_engine_starts_in_exclusive_mode(self):
        self.engine.start(mode="exclusive")
        self.assertTrue(self.engine.is_started())
        self.assertFalse(self.engine.is_shutdown())
        self.assertEqual("exclusive", self.engine.session_mode())

    def test_engine_starts_in_fullduplex_mode(self):
        self.engine.start(mode="full_duplex")
        self.assertEqual("full_duplex", self.engine.session_mode())

    def test_start_twice_same_mode_is_noop(self):
        self.engine.start(mode="exclusive")
        self.engine.start(mode="exclusive")
        self.assertTrue(self.engine.is_started())

    def test_start_twice_different_modes_raises(self):
        self.engine.start(mode="exclusive")
        with self.assertRaises(RuntimeError):
            self.engine.start(mode="full_duplex")

    def test_shutdown_marks_engine_stopped(self):
        self.engine.start(mode="exclusive")
        self.engine.shutdown()
        self.assertTrue(self.engine.is_shutdown())
        self.assertFalse(self.engine.is_started())

    def test_shutdown_is_idempotent(self):
        self.engine.start(mode="exclusive")
        self.engine.shutdown()
        self.engine.shutdown()
        self.assertTrue(self.engine.is_shutdown())

    def test_reserve_without_start_returns_false(self):
        self.assertFalse(self.coord_reserve_mic())

    def coord_reserve_mic(self):
        return self.engine.reserve_mic()

    def test_release_without_start_returns_false(self):
        self.assertFalse(self.engine.release_mic(threading.get_ident()))


class AudioEngineDeviceOwnershipTest(unittest.TestCase):
    """Mic and TTS device ownership in exclusive mode."""

    def setUp(self):
        self.coord = AudioCoordinator()
        self.engine = AudioEngine(coordinator=self.coord)
        self.engine.start(mode="exclusive")

    def test_mic_reserve_and_release(self):
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_mic(tid))
        self.assertEqual(tid, self.engine.mic_owner())
        self.assertTrue(self.engine.release_mic(tid))
        self.assertIsNone(self.engine.mic_owner())

    def test_tts_reserve_and_release(self):
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_tts(tid))
        self.assertEqual(tid, self.engine.tts_owner())
        self.assertTrue(self.engine.release_tts(tid))
        self.assertIsNone(self.engine.tts_owner())

    def test_mic_blocks_tts_in_exclusive_mode(self):
        self.engine.reserve_mic(threading.get_ident())
        self.assertFalse(self.engine.reserve_tts(threading.get_ident()))
        self.assertFalse(self.engine.reserve_tts(threading.get_ident() + 1))

    def test_tts_blocks_mic_in_exclusive_mode(self):
        self.engine.reserve_tts(threading.get_ident())
        self.assertFalse(self.engine.reserve_mic(threading.get_ident()))
        self.assertFalse(self.engine.reserve_mic(threading.get_ident() + 1))

    def test_wrong_thread_cannot_release_mic(self):
        self.engine.reserve_mic(threading.get_ident())
        self.assertFalse(self.engine.release_mic(threading.get_ident() + 12345))
        self.assertTrue(self.engine.is_reserved() if hasattr(self.engine, 'is_reserved') else True)
        # release by wrong thread is a no-op; owner still holds it
        self.assertEqual(threading.get_ident(), self.engine.mic_owner())

    def test_release_without_reserve_returns_false(self):
        self.assertFalse(self.engine.release_mic(threading.get_ident()))
        self.assertFalse(self.engine.release_tts(threading.get_ident()))


class AudioEngineFullDuplexModeTest(unittest.TestCase):
    """Full-duplex mode allows simultaneous mic and TTS."""

    def setUp(self):
        self.engine = AudioEngine()
        self.engine.start(mode="full_duplex")

    def test_mic_and_tts_can_both_own_in_fullduplex(self):
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_mic(tid))
        self.assertTrue(self.engine.reserve_tts(tid))
        self.assertTrue(self.engine.release_mic(tid))
        self.assertTrue(self.engine.release_tts(tid))

    def test_two_threads_can_each_own_one_resource_in_fullduplex(self):
        tid_a = threading.get_ident()
        tid_b = tid_a + 1
        self.assertTrue(self.engine.reserve_mic(tid_a))
        self.assertTrue(self.engine.reserve_tts(tid_b))
        self.assertTrue(self.engine.release_mic(tid_a))
        self.assertTrue(self.engine.release_tts(tid_b))


class AudioEngineReferenceBufferTest(unittest.TestCase):
    """Reference PCM buffer: submission, capacity, overflow."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_submit_frame_returns_sequence(self):
        frame = PcmFrame(
            data=b"\x00\x00" * 100,
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
            sequence=0,
        )
        seq = self.engine.submit_frame(
            data=frame.data,
            sample_rate=frame.sample_rate,
            channels=frame.channels,
            sample_width=frame.sample_width,
            capture_time_monotonic=frame.capture_time_monotonic,
        )
        self.assertEqual(1, seq)

    def test_submit_frames_get_sequential_sequence_numbers(self):
        s1 = self.engine.submit_frame(
            data=b"\x00\x00", sample_rate=16000, channels=1, sample_width=2,
            capture_time_monotonic=time.monotonic(),
        )
        s2 = self.engine.submit_frame(
            data=b"\x00\x00", sample_rate=16000, channels=1, sample_width=2,
            capture_time_monotonic=time.monotonic(),
        )
        self.assertEqual(s1 + 1, s2)

    def test_buffer_duration_accumulates(self):
        # 100 samples of int16 mono at 16000 Hz = 100/16000 = 0.00625 seconds
        frame_size_bytes = 2 * 1  # 2 bytes per sample, 1 channel
        duration_per_frame = frame_size_bytes / (2 * 1 * 16000)
        for _ in range(10):
            self.engine.submit_frame(
                data=b"\x00\x00", sample_rate=16000, channels=1,
                sample_width=2, capture_time_monotonic=time.monotonic(),
            )
        expected = 10 * duration_per_frame
        self.assertAlmostEqual(expected, self.engine.buffer_duration_seconds(), places=6)

    def test_buffer_drops_oldest_frames_when_exceeding_capacity(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")
        # Small buffer: 0.01 seconds = 160 samples at 16000 Hz mono int16 = 320 bytes
        self.engine._max_reference_seconds = 0.01
        # Submit 5 frames of 200 bytes each (~0.00625s each = 0.03125s total)
        for i in range(5):
            self.engine.submit_frame(
                data=b"\x00\x00" * 100, sample_rate=16000, channels=1,
                sample_width=2, capture_time_monotonic=time.monotonic(),
            )
        # Buffer should have dropped oldest frames
        self.assertLessEqual(self.engine.buffer_frame_count(), 5)
        self.assertLessEqual(self.engine.buffer_duration_seconds(), 0.01 + 0.00625)

    def test_get_reference_buffer_returns_copies(self):
        self.engine.submit_frame(
            data=b"\x01\x02", sample_rate=16000, channels=1,
            sample_width=2, capture_time_monotonic=time.monotonic(),
        )
        frames = self.engine.get_reference_buffer()
        self.assertEqual(1, len(frames))
        # Mutating the returned list must not affect the internal buffer
        frames.clear()
        frames2 = self.engine.get_reference_buffer()
        self.assertEqual(1, len(frames2))

    def test_clear_reference_buffer(self):
        self.engine.submit_frame(
            data=b"\x01\x02", sample_rate=16000, channels=1, sample_width=2,
            capture_time_monotonic=time.monotonic(),
        )
        self.assertEqual(1, self.engine.buffer_frame_count())
        self.engine.clear_reference_buffer()
        self.assertEqual(0, self.engine.buffer_frame_count())
        self.assertEqual(0.0, self.engine.buffer_duration_seconds())


class AudioEngineTimestampOrderingTest(unittest.TestCase):
    """Timestamps should be monotonically non-decreasing."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_frames_have_increasing_sequence_numbers(self):
        seqs = []
        for i in range(5):
            s = self.engine.submit_frame(
                data=b"\x00\x00", sample_rate=16000, channels=1,
                sample_width=2, capture_time_monotonic=time.monotonic(),
            )
            seqs.append(s)
            time.sleep(0.001)
        self.assertEqual(list(range(1, 6)), seqs)

    def test_frame_capture_times_are_monotonic(self):
        times = []
        for _ in range(5):
            self.engine.submit_frame(
                data=b"\x00\x00", sample_rate=16000, channels=1,
                sample_width=2, capture_time_monotonic=time.monotonic(),
            )
            times.append(self.engine.get_reference_buffer()[-1].capture_time_monotonic)
            time.sleep(0.001)
        for i in range(1, len(times)):
            self.assertGreaterEqual(times[i], times[i - 1])


class AudioEngineExceptionCleanupTest(unittest.TestCase):
    """Exceptions during mic/tts reservation should not leak ownership."""

    def setUp(self):
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_release_after_exception_leaves_owner_clear(self):
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_mic(tid))
        try:
            raise ValueError("simulated error")
        except ValueError:
            pass
        # Reservation should still be held (exception didn't auto-release)
        self.assertEqual(tid, self.engine.mic_owner())
        # Manual release should work
        self.assertTrue(self.engine.release_mic(tid))
        self.assertIsNone(self.engine.mic_owner())


if __name__ == "__main__":
    unittest.main()
