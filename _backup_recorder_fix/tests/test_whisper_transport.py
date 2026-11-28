"""Phase 2B-5 tests: whisper WebSocket transport and engine-based listen.

All tests are mocked — PyAudio and websocket-client are not available in the
main .venv. These tests verify the protocol framing, error handling, and
graceful degradation without physical hardware.
"""
from __future__ import annotations

import sys
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_engine import AudioEngine, SessionMode
from alan.audio_coordinator import AudioCoordinator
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


def _fake_websocket_module():
    """Build a fake websocket module with controllable WebSocketApp."""
    mock_app = MagicMock()
    mock_app.sock = MagicMock()
    mock_app.sock.connected = True

    module = types.SimpleNamespace(
        WebSocketApp=MagicMock(return_value=mock_app),
        ABNF=types.SimpleNamespace(OPCODE_BINARY=1),
    )
    return module, mock_app


class TestWhisperTransportProtocol(unittest.TestCase):
    """WebSocket protocol framing: start/audio/flush/stop."""

    def setUp(self):
        self.settings = FakeVoiceSettings()
        self.engine = AudioEngine(coordinator=AudioCoordinator())
        self.engine.start(mode="exclusive")

    def test_transport_start_frame_sent(self):
        """The start frame is sent with the model name."""
        mock_app = MagicMock()
        mock_app.sock = MagicMock()
        mock_app.sock.connected = True
        module = types.SimpleNamespace(
            WebSocketApp=MagicMock(return_value=mock_app),
            ABNF=types.SimpleNamespace(OPCODE_BINARY=1),
        )
        with patch.dict("sys.modules", {"websocket": module}):
            try:
                voice_mod._whisper_transport(self.settings, self.engine)
            except Exception:
                pass  # Expected: no audio frames, socket closes

        # Verify start frame was sent.
        sent_calls = [str(c) for c in mock_app.send.call_args_list]
        start_sent = any(
            '"type": "start"' in c and "tiny.en.pt" in c
            for c in sent_calls
        )
        self.assertTrue(start_sent, f"start frame not found in {sent_calls}")

    def test_transport_flush_and_stop_sent(self):
        """Flush and stop frames are sent at the end of a turn."""
        mock_app = MagicMock()
        mock_app.sock = MagicMock()
        mock_app.sock.connected = True
        module = types.SimpleNamespace(
            WebSocketApp=MagicMock(return_value=mock_app),
            ABNF=types.SimpleNamespace(OPCODE_BINARY=1),
        )
        with patch.dict("sys.modules", {"websocket": module}):
            # Provide one audio frame, then nothing.
            self.engine.submit_mic_capture_frame(
                data=b"\x01\x02" * 512,
                sample_rate=16000,
                channels=1,
                sample_width=2,
                capture_time_monotonic=time.monotonic(),
            )
            try:
                voice_mod._whisper_transport(self.settings, self.engine)
            except Exception:
                pass

        sent_calls = [str(c) for c in mock_app.send.call_args_list]
        flush_sent = any('"type": "flush"' in c for c in sent_calls)
        stop_sent = any('"type": "stop"' in c for c in sent_calls)
        self.assertTrue(flush_sent, f"flush frame not found in {sent_calls}")
        self.assertTrue(stop_sent, f"stop frame not found in {sent_calls}")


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


if __name__ == "__main__":
    unittest.main()
