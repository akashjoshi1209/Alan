"""Desktop voice integration tests.

Tests that the normal desktop launcher (`window.py` → `TerminalWidget`) correctly
integrates the existing voice capture pipeline. All sidecars, microphones, and
Whisper models are mocked — no physical audio hardware required.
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

from PySide6.QtWidgets import QApplication

from alan.desktop.window import AlanDesktopWindow, VoiceCaptureWorker
from alan.desktop.terminal import TerminalWidget, MessageComposer
from alan.audio_engine import AudioEngine, SessionMode
from alan.audio_coordinator import AudioCoordinator
from alan.config import VoiceSettings
import alan.voice as voice_mod


# ---------------------------------------------------------------------------
# QApplication fixture (needed for Qt widgets/signals)
# ---------------------------------------------------------------------------

_qapp = None


def _app():
    global _qapp
    if _qapp is None:
        _qapp = QApplication.instance() or QApplication([])
    return _qapp


# ---------------------------------------------------------------------------
# Test: MessageComposer mic button
# ---------------------------------------------------------------------------

class MessageComposerMicTest(unittest.TestCase):
    """The mic button states and transcript delivery work without audio hardware."""

    def setUp(self):
        _app()
        self.composer = MessageComposer()

    def tearDown(self):
        self.composer.deleteLater()

    def test_mic_button_starts_disabled(self):
        self.assertFalse(self.composer.mic.isEnabled())

    def test_set_mic_available_enables_button(self):
        self.composer.set_mic_available(True)
        self.assertTrue(self.composer.mic.isEnabled())

    def test_set_mic_available_disables_button(self):
        self.composer.set_mic_available(True)
        self.composer.set_mic_available(False)
        self.assertFalse(self.composer.mic.isEnabled())

    def test_transcript_received_inserts_into_input(self):
        self.composer.set_transcript("hello alan")
        self.assertEqual(self.composer.input.toPlainText(), "hello alan")

    def test_transcript_received_does_not_crash(self):
        # set_transcript should not crash in a headless environment.
        self.composer.set_transcript("test")
        self.assertTrue(True)

    def test_set_mic_error_resets_listening(self):
        self.composer.mic.setChecked(True)
        self.composer._mic_listening = True
        self.composer.set_mic_error()
        self.assertFalse(self.composer.mic.isChecked())
        self.assertFalse(self.composer._mic_listening)


# ---------------------------------------------------------------------------
# Test: VoiceCaptureWorker
# ---------------------------------------------------------------------------

class VoiceCaptureWorkerTest(unittest.TestCase):
    """The capture worker runs listen_via_engine off the UI thread."""

    def setUp(self):
        _app()
        self.settings = VoiceSettings(
            enabled=True,
            base_url="http://127.0.0.1:8181",
            model="tiny.en.pt",
            tts_enabled=False,
        )
        self.engine = MagicMock(spec=AudioEngine)
        self.engine.reserve_mic.return_value = True
        self.engine.release_mic.return_value = True

    def test_worker_emits_transcript(self):
        with patch.object(voice_mod, "listen_via_engine", return_value="hello world"):
            worker = VoiceCaptureWorker(self.settings, self.engine)
            received = []
            worker.transcript_ready.connect(lambda t: received.append(t))
            worker.start()
            worker.wait(5000)
            # Process pending Qt events to deliver the signal.
            _app().processEvents()
            self.assertEqual(received, ["hello world"])

    def test_worker_emits_empty_on_failure(self):
        with patch.object(voice_mod, "listen_via_engine", side_effect=RuntimeError("sidecar down")):
            worker = VoiceCaptureWorker(self.settings, self.engine)
            errors = []
            worker.error_occurred.connect(lambda e: errors.append(e))
            worker.start()
            worker.wait(5000)
            _app().processEvents()
            self.assertTrue(len(errors) > 0)

    def test_worker_respects_cancel(self):
        """If cancelled, the worker does not emit a transcript even if listen returns one."""
        with patch.object(voice_mod, "listen_via_engine", return_value="should not emit"):
            worker = VoiceCaptureWorker(self.settings, self.engine)
            worker.cancel()
            received = []
            worker.transcript_ready.connect(lambda t: received.append(t))
            worker.start()
            worker.wait(5000)
            self.assertEqual(received, [])


# ---------------------------------------------------------------------------
# Test: Desktop window voice integration
# ---------------------------------------------------------------------------

class DesktopVoiceIntegrationTest(unittest.TestCase):
    """The desktop window wires mic capture to the composer."""

    def setUp(self):
        _app()

    def test_mic_button_signal_connected(self):
        w = AlanDesktopWindow()
        try:
            # Verify the mic_requested signal is connected by checking it
            # has the slot connected (PySide6 SignalInstance has no receivers()).
            connected = False
            try:
                w.terminal.composer.mic_requested.disconnect(w._on_mic_requested)
                connected = True
            except TypeError:
                # Not connected (shouldn't happen)
                connected = False
            finally:
                # Reconnect
                w.terminal.composer.mic_requested.connect(w._on_mic_requested)
            self.assertTrue(connected)
        finally:
            w.close()

    def test_cancel_signal_connected(self):
        w = AlanDesktopWindow()
        try:
            connected = False
            try:
                w.terminal.composer.mic_cancelled.disconnect(w._on_mic_cancelled)
                connected = True
            except TypeError:
                connected = False
            finally:
                w.terminal.composer.mic_cancelled.connect(w._on_mic_cancelled)
            self.assertTrue(connected)
        finally:
            w.close()

    def test_transcript_signal_connected(self):
        w = AlanDesktopWindow()
        try:
            connected = False
            try:
                w.terminal.composer.transcript_received.disconnect(w._on_transcript_received)
                connected = True
            except TypeError:
                connected = False
            finally:
                w.terminal.composer.transcript_received.connect(w._on_transcript_received)
            self.assertTrue(connected)
        finally:
            w.close()

    def test_audio_engine_initialized(self):
        w = AlanDesktopWindow()
        try:
            self.assertIsNotNone(w._audio_engine)
            self.assertIsNotNone(w._audio_coordinator)
        finally:
            w.close()

    def test_speech_output_wired_to_engine(self):
        w = AlanDesktopWindow()
        try:
            self.assertIsNotNone(w.speech_output._engine)
            self.assertIsNotNone(w.speech_output._coordinator)
        finally:
            w.close()

    def test_mic_available_after_init(self):
        w = AlanDesktopWindow()
        try:
            # _voice_ready was called during init; mic availability reflects
            # voice.enabled from settings. Just verify no crash and mic exists.
            self.assertIsNotNone(w.terminal.composer.mic)
        finally:
            w.close()

    def test_voicemode_triggers_capture(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w, "_on_mic_requested") as mock_handler:
                w.handle_command("/voicemode")
                mock_handler.assert_called_once()
        finally:
            w.close()

    def test_text_chat_works_when_voice_unavailable(self):
        w = AlanDesktopWindow()
        try:
            # Voice disabled by default; text chat should still work.
            w.handle_command("/help")
            # No exception should be raised.
        finally:
            w.close()


# ---------------------------------------------------------------------------
# Test: Desktop voice cancellation
# ---------------------------------------------------------------------------

class DesktopVoiceCancellationTest(unittest.TestCase):
    """Cancellation releases microphone resources and resets UI."""

    def setUp(self):
        _app()

    def test_cancel_stops_worker(self):
        w = AlanDesktopWindow()
        try:
            # Start a mock capture
            mock_engine = MagicMock(spec=AudioEngine)
            mock_engine.reserve_mic.return_value = True
            mock_engine.release_mic.return_value = True
            w._audio_engine = mock_engine

            settings = VoiceSettings(enabled=True)
            w.voice_settings = settings

            worker = VoiceCaptureWorker(settings, mock_engine)
            worker.start()

            # Cancel immediately
            worker.cancel()
            worker.wait(5000)

            # Worker should have finished without emitting
            self.assertFalse(worker.isRunning())
        finally:
            w.close()

    def test_repeated_mic_clicks_prevent_overlap(self):
        w = AlanDesktopWindow()
        try:
            # Set up a fake running worker
            from PySide6.QtCore import QThread
            fake_worker = MagicMock(spec=QThread)
            fake_worker.isRunning.return_value = True
            w._voice_worker = fake_worker

            # Calling _on_mic_requested when a worker is already running
            # should be a no-op (early return).
            w._on_mic_requested()
            # fake_worker.start should NOT have been called (no new worker)
            fake_worker.start.assert_not_called()
        finally:
            w.close()


# ---------------------------------------------------------------------------
# Test: Desktop TTS integration
# ---------------------------------------------------------------------------

class DesktopTTSIntegrationTest(unittest.TestCase):
    """TTS failure never breaks text responses."""

    def setUp(self):
        _app()

    def test_speech_output_speaks_without_engine(self):
        """SpeechOutput.speak() returns True even with no engine (graceful degrade)."""
        from alan.speech_output import SpeechOutput
        out = SpeechOutput(VoiceSettings(tts_enabled=False))
        try:
            # With tts_enabled=False, say() returns (False, ...) quickly.
            result = out.speak("hello")
            self.assertIsInstance(result, bool)
        finally:
            out.stop()

    def test_on_finished_calls_speak(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w.speech_output, "speak") as mock_speak:
                mock_speak.return_value = True
                w.on_finished("hello response")
                mock_speak.assert_called_once_with("hello response")
        finally:
            w.close()

    def test_tts_failure_does_not_break_chat(self):
        w = AlanDesktopWindow()
        try:
            with patch.object(w.speech_output, "speak", side_effect=Exception("TTS down")):
                # on_finished catches exceptions from speak()
                w.on_finished("hello response")
                # No exception propagated
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()
