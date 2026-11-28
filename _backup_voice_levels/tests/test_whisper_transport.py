"""Phase 2B-5 tests: whisper WebSocket transport and engine-based listen.

All tests are mocked — PyAudio and websocket-client are not available in the
main .venv. These tests verify the protocol framing, error handling, and
graceful degradation without physical hardware.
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
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import whisper_recorder  # noqa: E402 -- stdlib-only at module scope

from alan.audio_engine import AudioEngine, SessionMode
from alan.audio_coordinator import AudioCoordinator
from alan.audio_ws_client import WebSocketClient
from alan.config import VoiceSettings
import alan.voice as voice_mod


class FakeVoiceSettings:
    """Minimal settings stand-in for transport tests."""

    def __init__(self):
        self.base_url = "http://127.0.0.1:8181"
        self.tts_base_url = "http://127.0.0.1:8182"
        self.model = "tiny.en.pt"
        self.language = ""
        self.api_key = ""
        self.threshold = 500
        self.silence_ms = 1200
        self.max_seconds = 2.0  # Short timeout so tests don't block
        self.device = 8
        self.tts_play = True
        self.tts_enabled = True
        self.tts_instruct = None
        self.tts_timeout = 10.0
        self.timeout = 10.0


class FakeWS:
    """A fake WebSocket client that records sent frames.

    When called (as WebSocketClient(...) does), returns self.
    """

    def __init__(self):
        self.sent = []
        self.is_connected_value = True

    def is_connected(self):
        return self.is_connected_value

    def connect(self):
        return True

    def send_text(self, text):
        self.sent.append(("text", text))

    def send_binary(self, data):
        self.sent.append(("binary", data))

    def close(self):
        pass

    def __call__(self, *args, **kwargs):
        return self


class TestWhisperTransportProtocol(unittest.TestCase):
    """WebSocket protocol framing: start/audio/flush/stop."""

    def setUp(self):
        self.settings = FakeVoiceSettings()
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_transport_start_frame_sent(self):
        """The start frame is sent with the model name."""
        engine = self.engine
        ws = FakeWS()

        with patch("alan.audio_ws_client.WebSocketClient", return_value=ws):
            try:
                voice_mod._whisper_transport(self.settings, engine)
            except Exception:
                pass  # Expected: no audio frames, socket closes

        # Verify start frame was sent.
        sent_texts = [c for c in ws.sent if c[0] == "text"]
        start_sent = any(
            '"type": "start"' in c[1] and "tiny.en.pt" in c[1]
            for c in sent_texts
        )
        self.assertTrue(start_sent, f"start frame not found in {sent_texts}")

    def test_transport_flush_and_stop_sent(self):
        """Flush and stop frames are sent at the end of a turn."""
        engine = self.engine
        ws = FakeWS()

        # Provide one audio frame, then nothing.
        engine.submit_mic_capture_frame(
            data=b"\x01\x02" * 512,
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
        )
        with patch("alan.audio_ws_client.WebSocketClient", return_value=ws):
            try:
                voice_mod._whisper_transport(self.settings, engine)
            except Exception:
                pass

        sent_texts = [c for c in ws.sent if c[0] == "text"]
        flush_sent = any('"type": "flush"' in c[1] for c in sent_texts)
        stop_sent = any('"type": "stop"' in c[1] for c in sent_texts)
        self.assertTrue(flush_sent, f"flush frame not found in {sent_texts}")
        self.assertTrue(stop_sent, f"stop frame not found in {sent_texts}")


class TestEngineBasedListen(unittest.TestCase):
    """listen_via_engine: reservation, capture, fallback behavior."""

    def setUp(self):
        self.settings = FakeVoiceSettings()
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_listen_via_engine_reserves_mic(self):
        """listen_via_engine attempts to reserve the mic and releases it."""
        result = voice_mod.listen_via_engine(self.settings, self.engine)
        self.assertEqual("", result)
        # Mic should not be left reserved after failure.
        self.assertIsNone(self.engine.mic_owner())

    def test_listen_via_engine_without_engine_start(self):
        """Engine not started: reserve_mic returns False."""
        engine2 = AudioEngine()
        result = voice_mod.listen_via_engine(self.settings, engine2)
        self.assertEqual("", result)

    def test_listen_via_engine_never_raises(self):
        """Even with various failure modes, listen_via_engine returns ""."""
        result = voice_mod.listen_via_engine(self.settings, self.engine)
        self.assertIsInstance(result, str)
        self.assertEqual("", result)


class TestEngineIntegrationWithCoordinator(unittest.TestCase):
    """Engine works with AudioCoordinator for logical locking."""

    def setUp(self):
        self.coord = AudioCoordinator()
        self.engine = AudioEngine(coordinator=self.coord)
        self.engine.start(mode="exclusive")

    def test_engine_mic_owner_tracking(self):
        tid = threading.get_ident()
        self.assertTrue(self.engine.reserve_mic(tid))
        self.assertEqual(tid, self.engine.mic_owner())
        self.assertTrue(self.engine.release_mic(tid))
        self.assertIsNone(self.engine.mic_owner())

    def test_engine_exclusive_mode_blocks_tts(self):
        tid = threading.get_ident()
        self.engine.reserve_mic(tid)
        self.assertFalse(self.engine.reserve_tts(tid))

    def test_engine_full_duplex_allows_both(self):
        engine2 = AudioEngine()
        engine2.start(mode="full_duplex")
        tid = threading.get_ident()
        self.assertTrue(engine2.reserve_mic(tid))
        self.assertTrue(engine2.reserve_tts(tid))
        engine2.release_mic(tid)
        engine2.release_tts(tid)


class TestRecorderReaderIdleness(unittest.TestCase):
    """The reader thread must idle through timeouts without changing the
    connection/error contract. Every socket below is a fake."""

    class FakeTimeout(Exception):
        pass

    class ScriptedWS:
        """recv() plays a fixed script; no socket is ever opened."""

        def __init__(self, script):
            self.script = list(script)
            self.calls = 0

        def recv(self):
            self.calls += 1
            if not self.script:
                raise AssertionError("recv() called after the script ended")
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        def close(self):
            pass

    def _fake_ws_module(self, timeout_exc=None):
        module = types.SimpleNamespace()
        if timeout_exc is not None:
            module.WebSocketTimeoutException = timeout_exc
        return module

    def test_reader_polls_through_timeout_then_reads_message(self):
        message = json.dumps({"is_partial": False, "data": {"text": "hello"}})
        ws = self.ScriptedWS(
            [self.FakeTimeout("idle 1"), self.FakeTimeout("idle 2"), message, None]
        )
        results = queue.Queue()
        stop = threading.Event()
        with patch.dict(
            "sys.modules", {"websocket": self._fake_ws_module(self.FakeTimeout)}
        ):
            whisper_recorder._reader(ws, results, stop)
        self.assertEqual(ws.calls, 4)
        self.assertEqual(results.get_nowait()["data"]["text"], "hello")
        self.assertTrue(stop.is_set())

    def test_reader_treats_builtin_timeout_as_idle(self):
        message = json.dumps({"is_partial": True, "data": {"text": "partial"}})
        ws = self.ScriptedWS([TimeoutError("idle"), message, None])
        results = queue.Queue()
        stop = threading.Event()
        with patch.dict("sys.modules", {"websocket": self._fake_ws_module()}):
            whisper_recorder._reader(ws, results, stop)
        self.assertEqual(ws.calls, 3)
        self.assertEqual(results.get_nowait()["data"]["text"], "partial")
        self.assertTrue(stop.is_set())

    def test_reader_ends_on_real_connection_error(self):
        ws = self.ScriptedWS(
            [self.FakeTimeout("idle"), ConnectionResetError(10054, "forcibly closed")]
        )
        results = queue.Queue()
        stop = threading.Event()
        with patch.dict(
            "sys.modules", {"websocket": self._fake_ws_module(self.FakeTimeout)}
        ):
            whisper_recorder._reader(ws, results, stop)
        self.assertEqual(ws.calls, 2)
        self.assertTrue(results.empty())
        self.assertTrue(stop.is_set())

    def test_reader_stops_when_stop_event_is_set(self):
        stop = threading.Event()
        timeout_exc = self.FakeTimeout

        class StoppingWS:
            def __init__(self):
                self.calls = 0

            def recv(self):
                self.calls += 1
                stop.set()
                raise timeout_exc("idle")

        ws = StoppingWS()
        with patch.dict("sys.modules", {"websocket": self._fake_ws_module(timeout_exc)}):
            whisper_recorder._reader(ws, queue.Queue(), stop)
        self.assertEqual(ws.calls, 1)
        self.assertTrue(stop.is_set())

    def test_main_connection_error_keeps_exit_code_and_message(self):
        class FakeWSException(Exception):
            pass

        fake_module = self._fake_ws_module(self.FakeTimeout)
        fake_module.ABNF = types.SimpleNamespace(OPCODE_BINARY=1)
        fake_module.WebSocketException = FakeWSException

        class FailingWS:
            def send(self, *_args, **_kwargs):
                raise ConnectionResetError(
                    10054, "An existing connection was forcibly closed by the remote host"
                )

            def recv(self):
                time.sleep(0.01)
                raise FakeWSException("reader closed")

            def close(self):
                pass

        fake_module.create_connection = lambda *_args, **_kwargs: FailingWS()
        audio = MagicMock()
        stream = MagicMock()
        stderr = io.StringIO()
        stdout = io.StringIO()
        with patch.dict("sys.modules", {"websocket": fake_module}), \
                patch.object(
                    whisper_recorder,
                    "check_ready",
                    return_value={"protocol_version": 1, "models": ["tiny.en.pt"]},
                ), \
                patch.object(
                    whisper_recorder, "_open_stream", return_value=(audio, stream, 8)
                ), \
                contextlib.redirect_stderr(stderr), \
                contextlib.redirect_stdout(stdout):
            code = whisper_recorder.main([
                "--url", "ws://127.0.0.1:8181/ws",
                "--model", "tiny.en.pt",
                "--device", "8",
                "--max-seconds", "1",
            ])

        self.assertEqual(code, 2)
        self.assertIn("sidecar connection dropped: ConnectionResetError:", stderr.getvalue())
        self.assertIn("forcibly closed by the remote host", stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")
        stream.close.assert_called_once_with()
        audio.terminate.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
