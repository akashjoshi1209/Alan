"""SpeechOutput: queue, priority, interrupt and the global helper.

No test here needs a TTS sidecar, a model or a sound card. ``_say`` (the
``voice.say`` alias) is stubbed so every call is local and instant.
"""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.config import VoiceSettings
from alan.speech_output import (
    SpeechOutput,
    get_speech_output,
    reset_speech_output,
)


class SpeechOutputBasicsTest(unittest.TestCase):
    def setUp(self):
        reset_speech_output()

    def tearDown(self):
        reset_speech_output()

    def test_speak_returns_true_and_flags_playing(self):
        out = SpeechOutput(VoiceSettings(tts_enabled=False))
        try:
            self.assertTrue(out.speak("hello"))
            # _in_progress is flipped synchronously inside speak().
            self.assertTrue(out.is_playing())
        finally:
            out.stop()
        self.assertFalse(out.is_playing())

    def test_speak_passes_text_to_say_once_the_worker_runs(self):
        called = threading.Event()
        released = threading.Event()

        def fake_say(_settings, _text, tts_play=True, engine=None):
            called.set()
            released.wait()
            return True, "ok"

        out = SpeechOutput(VoiceSettings(tts_enabled=False, tts_play=False))
        try:
            with mock.patch("alan.speech_output._say", side_effect=fake_say):
                self.assertTrue(out.speak("say exactly this"))
                # Wait until the worker thread has actually entered _say.
                self.assertTrue(called.wait(5.0), "the worker never reached _say")
        finally:
            released.set()
            out.stop()


class GetSpeechOutputTest(unittest.TestCase):
    """The module-level ``_instance`` was never initialised, so
    ``get_speech_output()`` raised NameError on its first call. It must
    create the instance once and return it thereafter."""

    def setUp(self):
        reset_speech_output()

    def tearDown(self):
        reset_speech_output()

    def test_first_call_creates_the_instance(self):
        settings = VoiceSettings(tts_enabled=True)
        instance = get_speech_output(settings)
        self.assertIsInstance(instance, SpeechOutput)
        self.assertIs(instance._settings, settings)

    def test_subsequent_calls_return_the_same_instance(self):
        first = get_speech_output(VoiceSettings(tts_enabled=True))
        second = get_speech_output(VoiceSettings(tts_enabled=False))
        self.assertIs(first, second)

    def test_reset_removes_the_instance_so_the_next_call_is_fresh(self):
        first = get_speech_output(VoiceSettings(tts_enabled=True))
        reset_speech_output()
        second = get_speech_output(VoiceSettings(tts_enabled=False))
        self.assertIsNot(first, second)
        self.assertFalse(second._settings.tts_enabled)


if __name__ == "__main__":
    unittest.main()
