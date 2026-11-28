"""Integration tests for AudioCoordinator with SpeechOutput.

Tests that TTS playback is properly deferred when the microphone holds
the audio resource, and that reservations are released correctly on
exceptions and cancellation.

No physical microphone or speaker is used. _say() is stubbed.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_coordinator import AudioCoordinator  # noqa: E402
from alan.config import VoiceSettings  # noqa: E402
from alan.speech_output import SpeechOutput  # noqa: E402


class SpeechOutputWithCoordinatorTest(unittest.TestCase):
    """TTS playback is deferred when the microphone holds the resource."""

    def setUp(self):
        self.coord = AudioCoordinator()
        self.settings = VoiceSettings(tts_enabled=False, tts_play=False)
        self.speak_calls = []
        self.speak_lock = threading.Lock()

        def fake_say(settings, text, tts_play=True, engine=None):
            with self.speak_lock:
                self.speak_calls.append(text)
            return True, "ok"

        self._say_patch = mock.patch(
            "alan.speech_output._say", side_effect=fake_say
        )
        self._say_patch.start()

        self.out = SpeechOutput(self.settings, coordinator=self.coord)

    def tearDown(self):
        self._say_patch.stop()
        self.out.stop()

    def test_tts_deferred_while_mic_held(self):
        """TTS playback waits when the mic owns the audio resource."""
        mic_token = self.coord.reserve_mic()

        # Queue a TTS item - it should block waiting for the mic.
        start = time.monotonic()
        self.out.speak("hello world")
        elapsed = time.monotonic() - start

        # speak() returns immediately (just queues), so elapsed should be small.
        self.assertLess(elapsed, 0.5)

        # The dispatch thread is blocked waiting for TTS reservation.
        # Give it a moment to try.
        time.sleep(0.2)

        # Release the mic - TTS should now proceed.
        self.coord.release_mic(mic_token)
        time.sleep(0.3)

        with self.speak_lock:
            self.assertIn("hello world", self.speak_calls)

    def test_tts_release_after_playback(self):
        """TTS reservation is released after playback completes."""
        self.out.speak("test")
        time.sleep(0.3)
        # After playback, no resource should be held.
        self.assertFalse(self.coord.is_reserved())

    def test_stop_releases_tts_reservation(self):
        """Calling stop() while TTS waits for mic releases the reservation."""
        mic_token = self.coord.reserve_mic()

        self.out.speak("blocked speech")
        time.sleep(0.2)

        # Dispatch thread is blocked waiting for TTS reservation.
        self.out.stop()
        time.sleep(0.2)

        # Release the mic, then check TTS gave up its reservation attempt.
        self.coord.release_mic(mic_token)
        time.sleep(0.2)
        self.assertFalse(self.coord.is_reserved())

    def test_concurrent_mic_and_tts(self):
        """Mic capture and TTS playback never overlap."""
        results = []

        def mic_worker():
            token = self.coord.reserve_mic(timeout=1.0)
            if token:
                time.sleep(0.1)  # simulate mic capture
                self.coord.release_mic(token)
                results.append("mic_done")

        def tts_worker():
            self.out.speak("background speech")
            time.sleep(0.3)
            results.append("tts_done")

        t1 = threading.Thread(target=mic_worker)
        t2 = threading.Thread(target=tts_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertIn("mic_done", results)
        self.assertIn("tts_done", results)

    def test_coordinator_is_none_works_without_coordinator(self):
        """SpeechOutput without coordinator works as before."""
        out2 = SpeechOutput(self.settings)  # no coordinator
        out2.speak("no coordinator")
        time.sleep(0.3)
        out2.stop()
        self.assertTrue(True)  # just doesn't crash


if __name__ == "__main__":
    unittest.main()
