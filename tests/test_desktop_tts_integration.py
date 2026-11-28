"""Desktop TTS integration tests.

Tests that the normal desktop launcher correctly integrates the existing TTS
pipeline. All sidecars and playback are mocked — no physical audio hardware
required.
"""

from __future__ import annotations

import sys
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PySide6.QtWidgets import QApplication

from alan.desktop.window import AlanDesktopWindow
from alan.desktop.terminal import TerminalWidget
from alan.speech_output import SpeechOutput
from alan.config import VoiceSettings


_qapp = None


def _app():
    global _qapp
    if _qapp is None:
        _qapp = QApplication.instance() or QApplication([])
    return _qapp


class DesktopTTSTest(unittest.TestCase):
    """TTS integration with the desktop window."""

    def setUp(self):
        _app()

    def test_speech_output_created(self):
        w = AlanDesktopWindow()
        try:
            self.assertIsInstance(w.speech_output, SpeechOutput)
        finally:
            w.close()

    def test_on_finished_calls_speak(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w.speech_output, "speak") as mock_speak:
                mock_speak.return_value = True
                w.on_finished("hello response")
                mock_speak.assert_called_once_with("hello response")
        finally:
            w.close()

    def test_tts_failure_does_not_break_response(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w.speech_output, "speak", side_effect=RuntimeError("sidecar down")):
                # on_finished wraps speak() in try/except
                w.on_finished("hello response")
                # Should not raise
        finally:
            w.close()

    def test_tts_empty_reply_no_speak(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w.speech_output, "speak") as mock_speak:
                w.on_finished("")
                mock_speak.assert_not_called()
        finally:
            w.close()

    def test_tts_speech_output_engine_wired(self):
        w = AlanDesktopWindow()
        try:
            self.assertIsNotNone(w.speech_output._engine)
            self.assertIsNotNone(w.speech_output._coordinator)
        finally:
            w.close()

    def test_tts_play_disabled_graceful(self):
        """SpeechOutput with tts_play=False synthesizes without playing."""
        out = SpeechOutput(VoiceSettings(tts_enabled=True, tts_play=False))
        try:
            # Should not raise even without a sidecar
            result = out.speak("test")
            self.assertIsInstance(result, bool)
        finally:
            out.stop()

    def test_tts_stop_clears_queue(self):
        out = SpeechOutput(VoiceSettings(tts_enabled=True, tts_play=False))
        try:
            out.speak("first")
            out.speak("second")
            self.assertTrue(out.is_playing())
            out.stop()
            self.assertFalse(out.is_playing())
        finally:
            out.stop()


if __name__ == "__main__":
    unittest.main()
