"""Neon desktop TTS integration: completed replies are spoken exactly once.

Run headless (offscreen Qt). No TTS sidecar, model or sound card is needed:
``SpeechOutput`` is replaced with a mock so only the Neon window's enqueue
logic and the neon_server do_POST speech path are under test.
"""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PySide6.QtWidgets import QApplication

from alan.desktop.neon_server import NeonHandler
from alan.desktop.window_neon import AlanNeonWindow
from alan.speech_output import SpeechOutput


class NeonSpeechInitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])
        # Door Watch is an autonomous background network/VLM loop. Starting it
        # here leaks a real watcher into unrelated tests (its snapshot fetch can
        # consume another test's global urlopen mock). This suite only needs the
        # speech wiring, so keep the watcher inert in-process.
        watcher_patch = mock.patch(
            "alan.vision.door_watch.DoorWatch.start", autospec=True
        )
        watcher_patch.start()
        cls.addClassCleanup(watcher_patch.stop)

    def test_init_alan_creates_speech_output_from_voice_settings(self):
        window = AlanNeonWindow()
        self.assertIsInstance(window.speech_output, SpeechOutput)

    def test_neon_handler_speech_output_is_set_by_window(self):
        window = AlanNeonWindow()
        self.assertIs(NeonHandler.speech_output, window.speech_output)


class NeonChatSpeechEnqueueTest(unittest.TestCase):
    """The /api/chat handler enqueues the completed reply for speech."""

    def setUp(self):
        # Reset class-level speech_output so each test starts clean.
        NeonHandler.speech_output = None

    def _post_chat(self, message: str, alan):
        """POST /api/chat against a real ThreadingHTTPServer and return JSON."""
        NeonHandler.alan = alan
        server = ThreadingHTTPServer(("127.0.0.1", 0), NeonHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = Request(
                f"http://127.0.0.1:{server.server_port}/api/chat",
                data=json.dumps({"message": message}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(request, timeout=5) as response:
                return json.loads(response.read().decode("utf-8"))
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            NeonHandler.alan = None

    def test_non_empty_reply_is_spoken_exactly_once(self):
        class AlanStub:
            def ask(self, message):
                return "the answer stands"

        mock_speech = mock.MagicMock()
        NeonHandler.speech_output = mock_speech

        result = self._post_chat("hello", AlanStub())

        self.assertEqual(result["reply"], "the answer stands")
        mock_speech.speak.assert_called_once_with("the answer stands")

    def test_empty_reply_is_not_spoken(self):
        class AlanStub:
            def ask(self, message):
                return ""

        mock_speech = mock.MagicMock()
        NeonHandler.speech_output = mock_speech

        result = self._post_chat("hello", AlanStub())

        self.assertEqual(result["reply"], "")
        mock_speech.speak.assert_not_called()

    def test_speech_failure_does_not_break_chat(self):
        class AlanStub:
            def ask(self, message):
                return "the answer stands"

        mock_speech = mock.MagicMock()
        mock_speech.speak.side_effect = RuntimeError("sidecar is down")
        NeonHandler.speech_output = mock_speech

        result = self._post_chat("hello", AlanStub())

        # The chat response is still returned even though speech failed.
        self.assertEqual(result["reply"], "the answer stands")
        mock_speech.speak.assert_called_once_with("the answer stands")

    def test_no_speech_output_installed_does_not_crash(self):
        class AlanStub:
            def ask(self, message):
                return "the answer stands"

        # speech_output is None (not installed by window in tests).
        NeonHandler.speech_output = None

        result = self._post_chat("hello", AlanStub())

        self.assertEqual(result["reply"], "the answer stands")


if __name__ == "__main__":
    unittest.main()
