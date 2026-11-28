"""Desktop voice cancellation tests.

Tests that microphone capture can be cancelled, releases resources, and
prevents overlapping sessions. All audio is mocked — no hardware required.
"""

from __future__ import annotations

import sys
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QThread

from alan.desktop.window import AlanDesktopWindow, VoiceCaptureWorker
from alan.audio_engine import AudioEngine
from alan.config import VoiceSettings


_qapp = None


def _app():
    global _qapp
    if _qapp is None:
        _qapp = QApplication.instance() or QApplication([])
    return _qapp


class DesktopVoiceCancellationTest(unittest.TestCase):
    """Cancellation and overlap prevention for voice capture."""

    def setUp(self):
        _app()

    def test_worker_cancel_flag(self):
        settings = VoiceSettings(enabled=True)
        engine = MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = True
        engine.release_mic.return_value = True

        worker = VoiceCaptureWorker(settings, engine)
        worker.cancel()
        self.assertTrue(worker._cancelled)

    def test_cancel_prevents_transcript_emit(self):
        settings = VoiceSettings(enabled=True)
        engine = MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = True
        engine.release_mic.return_value = True

        with patch(
            "alan.desktop.window.voice_mod.listen_via_engine", return_value="should not emit"
        ):
            worker = VoiceCaptureWorker(settings, engine)
            worker.cancel()
            received = []
            worker.transcript_ready.connect(lambda t: received.append(t))
            worker.start()
            worker.wait(5000)
            self.assertEqual(received, [])

    def test_no_overlapping_capture_sessions(self):
        w = AlanDesktopWindow()
        try:
            # Simulate an active worker
            fake_worker = MagicMock(spec=QThread)
            fake_worker.isRunning.return_value = True
            w._voice_worker = fake_worker

            # Calling _on_mic_requested again should be a no-op
            with patch.object(w, "_voice_ready", return_value=(True, "ready")):
                w._on_mic_requested()
                # fake_worker.start should NOT have been called again
                fake_worker.start.assert_not_called()
        finally:
            w.close()

    def test_cancel_sets_voice_cancelled_flag(self):
        w = AlanDesktopWindow()
        try:
            w._on_mic_cancelled()
            self.assertTrue(w._voice_cancelled)
        finally:
            w.close()

    def test_worker_finished_clears_reference(self):
        w = AlanDesktopWindow()
        try:
            fake_worker = MagicMock(spec=QThread)
            fake_worker.isRunning.return_value = False
            w._voice_worker = fake_worker
            w._on_voice_worker_finished()
            self.assertIsNone(w._voice_worker)
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()
