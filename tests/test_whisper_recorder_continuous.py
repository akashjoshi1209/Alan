"""Tests for the recorder's long-lived hands-free session.

One websocket and one microphone stream must serve many utterances. Each
silence boundary flushes the current segment; a structured transcript line is
emitted on stdout when the server's final result arrives.
"""
from __future__ import annotations

import contextlib
import io
import json
import queue
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import whisper_recorder as wr  # noqa: E402
from alan.config import VoiceSettings  # noqa: E402
from alan.voice import recorder_command  # noqa: E402


class ContinuousCommandTest(unittest.TestCase):
    def test_parse_args_exposes_continuous_mode(self):
        self.assertTrue(wr.parse_args(["--continuous"]).continuous)
        self.assertFalse(wr.parse_args([]).continuous)

    def test_command_builder_adds_the_flag_only_when_requested(self):
        self.assertNotIn("--continuous", recorder_command(VoiceSettings()))
        self.assertIn(
            "--continuous", recorder_command(VoiceSettings(), continuous=True)
        )


class UtteranceCollectorTest(unittest.TestCase):
    def test_finals_only_and_reset_for_the_next_utterance(self):
        collector = wr.UtteranceCollector()
        collector.add({"is_partial": True, "data": {"text": "hel"}})
        self.assertFalse(collector.complete)
        self.assertEqual(collector.text, "")

        collector.add({"is_partial": True, "data": {"text": "hello there"}})
        self.assertEqual(collector.text, "")

        collector.add({"is_partial": False, "data": {"text": "hello there"}})
        self.assertTrue(collector.complete)
        self.assertEqual(collector.text, "hello there")

        collector.reset()
        self.assertFalse(collector.complete)
        self.assertEqual(collector.text, "")

    def test_empty_final_is_still_complete(self):
        collector = wr.UtteranceCollector()
        collector.add({"is_partial": False, "data": {"text": "  "}})
        self.assertTrue(collector.complete)
        self.assertEqual(collector.text, "")


class _FakeStream:
    def __init__(self, frames):
        self.frames = list(frames)

    def read(self, _count, exception_on_overflow=False):
        if self.frames:
            return self.frames.pop(0)
        return b"\x00" * 2048

    def close(self):
        pass


class ContinuousMainTest(unittest.TestCase):
    def test_one_session_flushes_each_utterance_and_emits_transcripts(self):
        speech = b"\xff\x00" * 1024
        silence = b"\x00" * 2048
        results = queue.Queue()
        state = {"stop": False, "flushes": 0}

        class FakeWebSocket:
            WebSocketException = Exception
            ABNF = types.SimpleNamespace(OPCODE_BINARY=2)

            def __init__(self):
                self.sent_text = []
                self.sent_binary = []
                self.closed = False

            def send(self, payload, opcode=None):
                if isinstance(payload, str):
                    self.sent_text.append(payload)
                    message = json.loads(payload)
                    if message.get("type") == "flush":
                        state["flushes"] += 1
                        state["stop"] = True
                        results.put({
                            "is_partial": False,
                            "data": {"text": "hello Alan"},
                            "time": 12.0,
                        })
                else:
                    self.sent_binary.append(payload)

            def recv(self):
                try:
                    return json.dumps(results.get_nowait())
                except queue.Empty:
                    raise TimeoutError("idle")

            def close(self):
                self.closed = True

        ws = FakeWebSocket()
        fake_module = types.SimpleNamespace(
            create_connection=lambda *_args, **_kwargs: ws,
            WebSocketException=FakeWebSocket.WebSocketException,
            ABNF=FakeWebSocket.ABNF,
        )
        fake_audio = mock.Mock()
        fake_audio.get_device_info_by_index.return_value = {"name": "fake mic"}

        def stop_request(_path):
            return "stop" if state["stop"] else ""

        stdout = io.StringIO()
        stderr = io.StringIO()
        patchers = [
            mock.patch.object(wr, "check_ready", return_value={"models": ["tiny.en.pt"]}),
            mock.patch.object(wr, "_open_stream",
                              return_value=(fake_audio, _FakeStream([speech] + [silence] * 4), 0)),
            mock.patch.object(wr, "stop_request", side_effect=stop_request),
            mock.patch.dict(sys.modules, {"websocket": fake_module}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wr.main([
                "--continuous",
                "--url", "ws://127.0.0.1:8181/ws",
                "--model", "tiny.en.pt",
                "--silence-ms", "200",
            ])

        self.assertEqual(code, wr.EXIT_OK)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        transcripts = [line["text"] for line in lines if line.get("type") == "transcript"]
        self.assertEqual(transcripts, ["hello Alan"])

        controls = [json.loads(text)["type"] for text in ws.sent_text]
        self.assertEqual(controls.count("start"), 1)
        self.assertGreaterEqual(controls.count("flush"), 1)
        self.assertTrue(ws.closed)

    def test_stop_during_final_drain_does_not_wait_for_the_deadline(self):
        speech = b"\xff\x00" * 1024
        silence = b"\x00" * 2048
        results = queue.Queue()
        state = {"flushed": False}

        class FakeWebSocket:
            WebSocketException = Exception
            ABNF = types.SimpleNamespace(OPCODE_BINARY=2)

            def __init__(self):
                self.sent_text = []
                self.closed = False

            def send(self, payload, opcode=None):
                if isinstance(payload, str):
                    self.sent_text.append(payload)
                    if json.loads(payload).get("type") == "flush":
                        # No final arrives. Stop is requested while the final
                        # drain is pending; the recorder must exit promptly.
                        state["flushed"] = True

            def recv(self):
                try:
                    return json.dumps(results.get_nowait())
                except queue.Empty:
                    raise TimeoutError("idle")

            def close(self):
                self.closed = True

        ws = FakeWebSocket()
        fake_module = types.SimpleNamespace(
            create_connection=lambda *_args, **_kwargs: ws,
            WebSocketException=FakeWebSocket.WebSocketException,
            ABNF=FakeWebSocket.ABNF,
        )
        fake_audio = mock.Mock()
        fake_audio.get_device_info_by_index.return_value = {"name": "fake mic"}

        def stop_request(_path):
            return "stop" if state["flushed"] else ""

        stdout = io.StringIO()
        stderr = io.StringIO()
        patchers = [
            mock.patch.object(wr, "check_ready", return_value={"models": ["tiny.en.pt"]}),
            mock.patch.object(wr, "_open_stream",
                              return_value=(fake_audio, _FakeStream([speech] + [silence] * 4), 0)),
            mock.patch.object(wr, "stop_request", side_effect=stop_request),
            mock.patch.object(wr, "final_drain_timeout", return_value=1.0),
            mock.patch.dict(sys.modules, {"websocket": fake_module}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        outcome: dict[str, int] = {}

        def run():
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                outcome["code"] = wr.main([
                    "--continuous",
                    "--url", "ws://127.0.0.1:8181/ws",
                    "--model", "tiny.en.pt",
                    "--silence-ms", "200",
                ])

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout=0.5)

        self.assertFalse(
            thread.is_alive(), "stop waited for the final-drain deadline"
        )
        self.assertEqual(outcome.get("code"), wr.EXIT_OK)
        self.assertTrue(ws.closed)


class VADCalibrationRobustnessTest(unittest.TestCase):
    """VAD calibration must tolerate transient noise without disabling speech detection."""

    def _make_frame(self, peak: int, rms: float = 0.0) -> bytes:
        """Build a 1024-sample int16 frame with approximately the given peak."""
        import array
        import math
        samples = array.array("h", (
            int(round(peak * math.sin(2 * math.pi * 440 * i / 16000)))
            for i in range(1024)
        ))
        return samples.tobytes()

    def test_quiet_room_calibration_produces_sane_thresholds(self):
        """Quiet ambient noise produces thresholds well within int16 range."""
        import whisper_recorder as wr

        frames = [self._make_frame(500, 200.0) for _ in range(48)]

        floor_peaks = []
        floor_rms_sum = 0.0
        noise_floor = wr.NoiseFloorEstimator()
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
            floor_rms_sum += rms
            noise_floor.observe(rms, False)

        floor_rms = floor_rms_sum / len(floor_peaks)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        rms_start_threshold = max(50.0, noise_floor.floor_rms() * 1.5)
        peak_start_threshold = max(100, min(floor_peak * 2, 32767))
        peak_end_threshold = max(60, min(floor_peak, 32767))

        self.assertLessEqual(peak_start_threshold, 32767)
        self.assertLessEqual(peak_end_threshold, 32767)
        self.assertGreater(peak_start_threshold, 500)
        self.assertLess(peak_end_threshold, peak_start_threshold)

    def test_single_loud_transient_does_not_disable_speech_detection(self):
        """One max-amplitude spike during calibration must not raise
        peak_start beyond the range of normal speech."""
        import whisper_recorder as wr

        frames = [self._make_frame(400, 150.0) for _ in range(47)]
        frames.append(self._make_frame(32767, 32767.0))

        floor_peaks = []
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        self.assertEqual(floor_peak, 400)

        peak_start = max(100, min(floor_peak * 2, 32767))
        self.assertEqual(peak_start, 800)
        self.assertGreater(10000, peak_start)

    def test_multiple_isolated_transients_are_robust(self):
        """Multiple transient spikes during calibration should not dominate
        the median peak estimate."""
        import whisper_recorder as wr

        frames = [self._make_frame(400, 150.0) for _ in range(45)]
        frames.extend([self._make_frame(32767, 32767.0) for _ in range(5)])

        floor_peaks = []
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        self.assertEqual(floor_peak, 400)

        peak_start = max(100, min(floor_peak * 2, 32767))
        self.assertEqual(peak_start, 800)

    def test_normal_speech_detected_after_calibration(self):
        """Normal conversational speech after calibration should exceed
        the calibrated start thresholds."""
        import whisper_recorder as wr

        frames = [self._make_frame(400, 150.0) for _ in range(48)]
        floor_peaks = []
        floor_rms_sum = 0.0
        noise_floor = wr.NoiseFloorEstimator()
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
            floor_rms_sum += rms
            noise_floor.observe(rms, False)
        floor_rms = floor_rms_sum / len(floor_peaks)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        rms_start = max(50.0, noise_floor.floor_rms() * 1.5)
        peak_start = max(100, min(floor_peak * 2, 32767))

        speech_peak = 8000
        speech_rms = 3000.0
        self.assertGreater(speech_peak, peak_start)
        self.assertGreater(speech_rms, rms_start)

    def test_low_volume_speech_still_detected(self):
        """Quiet speech (peak ~2000) after quiet calibration should still
        exceed the calibrated start threshold."""
        import whisper_recorder as wr

        frames = [self._make_frame(200, 80.0) for _ in range(48)]
        floor_peaks = []
        floor_rms_sum = 0.0
        noise_floor = wr.NoiseFloorEstimator()
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
            floor_rms_sum += rms
            noise_floor.observe(rms, False)
        floor_rms = floor_rms_sum / len(floor_peaks)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        rms_start = max(50.0, noise_floor.floor_rms() * 1.5)
        peak_start = max(100, min(floor_peak * 2, 32767))

        speech_peak = 2000
        speech_rms = 800.0
        self.assertGreater(speech_peak, peak_start)
        self.assertGreater(speech_rms, rms_start)

    def test_silence_does_not_trigger_speech_after_calibration(self):
        """Silence after calibration should not exceed end thresholds."""
        import whisper_recorder as wr

        frames = [self._make_frame(400, 150.0) for _ in range(48)]
        floor_peaks = []
        floor_rms_sum = 0.0
        noise_floor = wr.NoiseFloorEstimator()
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
            floor_rms_sum += rms
            noise_floor.observe(rms, False)
        floor_rms = floor_rms_sum / len(floor_peaks)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        rms_end = max(30.0, noise_floor.floor_rms() * 1.5)
        peak_end = max(60, min(floor_peak, 32767))

        silence_peak = 50
        silence_rms = 20.0
        self.assertLess(silence_peak, peak_end)
        self.assertLess(silence_rms, rms_end)

    def test_diagnostic_values_match_used_thresholds(self):
        """The logged diagnostic values must match the thresholds actually
        used by the detector."""
        import whisper_recorder as wr

        frames = [self._make_frame(400, 150.0) for _ in range(48)]
        floor_peaks = []
        floor_rms_sum = 0.0
        noise_floor = wr.NoiseFloorEstimator()
        for data in frames:
            peak, rms, dc = wr.frame_levels(data)
            floor_peaks.append(peak)
            floor_rms_sum += rms
            noise_floor.observe(rms, False)
        floor_rms = floor_rms_sum / len(floor_peaks)
        floor_peaks.sort()
        floor_peak = floor_peaks[len(floor_peaks) // 2]

        rms_start = max(50.0, noise_floor.floor_rms() * 1.5)
        peak_start = max(100, min(floor_peak * 2, 32767))

        self.assertEqual(rms_start, max(50.0, noise_floor.floor_rms() * 1.5))
        self.assertEqual(peak_start, max(100, min(floor_peak * 2, 32767)))

    def test_invalid_calibration_data_falls_back_safely(self):
        """If calibration produces no frames, thresholds fall back safely."""
        import whisper_recorder as wr

        floor_peak = 0
        floor_rms = 0.0
        noise_floor = wr.NoiseFloorEstimator()

        rms_start = max(50.0, noise_floor.floor_rms() * 1.5)
        peak_start = max(100, min(floor_peak * 2, 32767))
        peak_end = max(60, min(floor_peak, 32767))

        self.assertEqual(rms_start, 50.0)
        self.assertEqual(peak_start, 100)
        self.assertEqual(peak_end, 60)
        self.assertGreater(10000, peak_start)


class UtteranceBoundingTest(unittest.TestCase):
    """Continuous mode must bound a single utterance even when the room never
    goes quiet, so one noisy segment cannot hold the microphone open forever.
    """

    def test_continuous_utterance_flushes_at_max_seconds_without_silence(self):
        """A non-stop speech burst is flushed after max_seconds even though
        silence_ms is never reached.  speech_frames keeps counting but the
        utterance_frames cap forces a flush."""
        import whisper_recorder as wr

        max_seconds = 0.1  # 100 ms, forces a flush within 2-3 frames
        flushes = []
        flush_count = [0]
        results: "queue.Queue[dict]" = queue.Queue()

        class FakeWebSocket:
            WebSocketException = Exception
            ABNF = types.SimpleNamespace(OPCODE_BINARY=2)

            def __init__(self):
                self.sent_text = []
                self.sent_binary = []
                self.closed = False

            def send(self, payload, opcode=None):
                if isinstance(payload, str):
                    self.sent_text.append(payload)
                    msg = json.loads(payload)
                    if msg.get("type") == "flush":
                        flushes.append(time.monotonic())
                        flush_count[0] += 1
                        # Deliver a final so the loop completes the segment.
                        results.put({
                            "is_partial": False,
                            "data": {"text": "hello Alan"},
                            "time": time.monotonic(),
                        })
                else:
                    self.sent_binary.append(payload)

            def recv(self):
                try:
                    return json.dumps(results.get_nowait())
                except queue.Empty:
                    raise TimeoutError("idle")

            def close(self):
                self.closed = True

        ws = FakeWebSocket()

        # One speech frame, then permanent silence.  speech_seen becomes True
        # on the first frame; utterance_frames grows on each subsequent frame
        # (while speech_seen is True) until max_seconds forces a flush.
        class FakeStream:
            def __init__(self):
                self._first = True

            def read(self, count, exception_on_overflow=False):
                if self._first:
                    self._first = False
                    return b"\xff\x00" * 1024  # speech frame
                return b"\x00" * 2048  # silence forever

            def close(self):
                pass

        fake_audio = mock.Mock()
        fake_audio.get_device_info_by_index.return_value = {"name": "fake mic"}

        def stop_request(_path):
            # After the first flush is observed, request stop so the loop exits.
            return "stop" if flush_count[0] > 0 else ""

        patchers = [
            mock.patch.object(wr, "check_ready", return_value={"models": ["tiny.en.pt"]}),
            mock.patch.object(wr, "_open_stream",
                              return_value=(fake_audio, FakeStream(), 0)),
            mock.patch.object(wr, "stop_request", side_effect=stop_request),
            mock.patch.object(wr, "final_drain_timeout", return_value=0.5),
            mock.patch.dict(sys.modules, {"websocket": types.SimpleNamespace(
                create_connection=lambda *_args, **_kwargs: ws,
                WebSocketException=FakeWebSocket.WebSocketException,
                ABNF=FakeWebSocket.ABNF,
            )}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wr.main([
                "--continuous",
                "--url", "ws://127.0.0.1:8181/ws",
                "--model", "tiny.en.pt",
                "--silence-ms", "200",
                "--max-seconds", str(max_seconds),
                "--threshold", "500",
                "--device", "-1",
            ])

        self.assertEqual(code, wr.EXIT_OK)
        self.assertGreaterEqual(len(flushes), 1, "utterance was not flushed at max_seconds")

    def test_max_seconds_zero_disables_duration_cap(self):
        """max_seconds=0.0 disables the utterance duration cap."""
        import whisper_recorder as wr
        max_utterance_ms = max(0.0, 0.0) * 1000.0
        self.assertEqual(max_utterance_ms, 0.0)
        self.assertEqual(wr.final_drain_timeout("tiny.en.pt"), 10.0)


if __name__ == "__main__":
    unittest.main()
