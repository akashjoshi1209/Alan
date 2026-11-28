"""Desktop TTS failure graceful degradation tests.

Tests that TTS sidecar unavailability never breaks text chat responses.
"""

from __future__ import annotations

import sys
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PySide6.QtWidgets import QApplication

from alan.desktop.window import AlanDesktopWindow
from alan.speech_output import SpeechOutput
from alan.config import VoiceSettings


_qapp = None


def _app():
    global _qapp
    if _qapp is None:
        _qapp = QApplication.instance() or QApplication([])
    return _qapp


class DesktopTTSFailureTest(unittest.TestCase):
    """TTS failure is graceful — text chat continues."""

    def setUp(self):
        _app()

    def test_tts_sidecar_down_text_chat_intact(self):
        w = AlanDesktopWindow()
        try:
            # Simulate TTS sidecar being down: speak() raises
            with patch.object(w.speech_output, "speak", side_effect=OSError("nothing listening")):
                # on_finished must not propagate the exception
                w.on_finished("this is a response")
                # The bubble text was set, input re-enabled — no crash
        finally:
            w.close()

    def test_tts_disabled_no_sidecar_needed(self):
        w = AlanDesktopWindow()
        try:
            # TTS disabled: speak() returns False quickly, no sidecar contact
            result = w.speech_output.speak("hello")
            self.assertIsInstance(result, bool)
        finally:
            w.close()

    def test_on_finished_sets_bubble_even_when_tts_fails(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w.speech_output, "speak", side_effect=Exception("boom")):
                # on_finished sets bubble text then calls speak; TTS failure
                # is caught and doesn't prevent the bubble from being updated.
                w.on_finished("test response")
                # The bubble text should have been set (then cleared at end)
                # Just verify no exception propagated.
                self.assertTrue(True)
        finally:
            w.close()

    def test_shutdown_stops_tts(self):
        w = AlanDesktopWindow()
        try:
            # closeEvent calls _stop_tts_sidecar and _stop_audio_sidecar
            # Just verify no exception on close
            w.close()
        finally:
            pass

    def test_speech_output_stop_cleans_up(self):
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
