"""Desktop TTS integration: on_finished() speaks each completed reply once.

Run headless (offscreen Qt). No TTS sidecar, model or sound card is needed:
``SpeechOutput`` is replaced with a mock so only the window's enqueue logic is
under test.
"""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PySide6.QtWidgets import QApplication

from alan.desktop.window import AlanDesktopWindow
from alan.speech_output import SpeechOutput


class DesktopSpeechIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = AlanDesktopWindow()

    def test_init_alan_creates_speech_output_from_voice_settings(self):
        self.assertIsInstance(self.window.speech_output, SpeechOutput)

    def test_on_finished_speaks_a_non_empty_reply_exactly_once(self):
        self.window.speech_output = mock.MagicMock()
        self.window.on_finished("the answer stands")
        self.window.speech_output.speak.assert_called_once_with("the answer stands")

    def test_on_finished_does_not_speak_an_empty_reply(self):
        self.window.speech_output = mock.MagicMock()
        self.window.on_finished("")
        self.window.speech_output.speak.assert_not_called()

    def test_on_finished_swallows_speech_failures(self):
        self.window.speech_output = mock.MagicMock()
        self.window.speech_output.speak.side_effect = RuntimeError("sidecar is down")
        # A down sidecar costs the sound, never the turn: on_finished must not
        # raise and must still have enqueued the reply exactly once.
        self.window.on_finished("the answer stands")
        self.window.speech_output.speak.assert_called_once_with("the answer stands")


if __name__ == "__main__":
    unittest.main()
