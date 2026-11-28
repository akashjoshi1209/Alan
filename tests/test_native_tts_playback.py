"""Regression tests for native-rate Piper playback through the audio sidecar."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from alan.audio_engine import CAPTURE_SAMPLE_RATE, PLAYBACK_SAMPLE_RATE


class NativePlaybackWiringTest(unittest.TestCase):
    """The speaker must run at Piper's rate, not the microphone's rate."""

    def test_capture_and_playback_rates_are_the_expected_pair(self) -> None:
        self.assertEqual(16000, CAPTURE_SAMPLE_RATE)
        self.assertEqual(22050, PLAYBACK_SAMPLE_RATE)

    def test_desktop_and_cli_engines_request_native_playback(self) -> None:
        for relative in (
            "src/alan/desktop/window.py",
            "src/alan/desktop/window_neon.py",
            "src/alan/cli.py",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn(
                "playback_sample_rate=PLAYBACK_SAMPLE_RATE",
                source,
                f"{relative} still opens the speaker at the microphone rate",
            )


if __name__ == "__main__":
    unittest.main()
