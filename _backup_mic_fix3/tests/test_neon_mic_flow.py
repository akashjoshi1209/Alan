"""Focused, headless tests for the Neon mic/listen path.

No microphone, audio device, HTTP server or sidecar is started. The voice
module, the sidecar lifecycle holder and the HTTP handler's transport are all
mocked; the UI contract is checked against the shipped HTML source.
"""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from alan.config import VoiceSettings  # noqa: E402
from alan.desktop import neon_server as ns  # noqa: E402
from alan.desktop.neon_server import NeonHandler  # noqa: E402
from alan.speech_output import SpeechOutput  # noqa: E402


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in: no sockets, no real server."""

    def __init__(self, path: str, body: bytes = b""):
        self.path = path
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.headers = {"Content-Length": str(len(body))}
        self.status = None
        self.sent_headers = []

    def send_response(self, code, *_args):
        self.status = code

    def send_header(self, key, value):
        self.sent_headers.append((key, value))

    def end_headers(self):
        pass

    def body_json(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class VoiceStatusRouteTest(unittest.TestCase):
    def setUp(self):
        settings = SimpleNamespace(voice=VoiceSettings(enabled=True))
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch.object(ns, "speech_output", None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_get_is_reachable_and_shares_the_post_payload(self):
        note = "ready on http://127.0.0.1:8181/ready"
        with mock.patch("alan.voice.ready", return_value=(True, note)):
            get_handler = _FakeHandler("/api/voice/status")
            NeonHandler.do_GET(get_handler)
            post_handler = _FakeHandler("/api/voice/status", b"{}")
            NeonHandler.do_POST(post_handler)

        self.assertEqual(get_handler.status, 200)
        self.assertEqual(post_handler.status, 200)
        self.assertEqual(get_handler.body_json(), post_handler.body_json())
        payload = get_handler.body_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["note"], note)
        self.assertIn("speaking", payload)
        self.assertIn("can_start", payload)

    def test_status_probe_failure_has_a_usable_error_shape(self):
        with mock.patch("alan.voice.ready", side_effect=RuntimeError("probe exploded")):
            handler = _FakeHandler("/api/voice/status")
            NeonHandler.do_GET(handler)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["speaking"])
        self.assertFalse(payload["can_start"])
        self.assertIn("probe exploded", payload["error"])

    def test_unreachable_sidecar_is_startable_but_not_ready(self):
        launcher = mock.Mock()
        patcher = mock.patch.object(ns, "voice_sidecar", launcher)
        patcher.start()
        self.addCleanup(patcher.stop)
        note = "not reachable at http://127.0.0.1:8181/ready (nothing is listening)"

        with mock.patch("alan.voice.ready", return_value=(False, note)):
            handler = _FakeHandler("/api/voice/status")
            NeonHandler.do_GET(handler)

        payload = handler.body_json()
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["can_start"])
        self.assertIn("nothing is listening", payload["note"])

    def test_status_exposes_capture_without_claiming_readiness(self):
        note = "not reachable at http://127.0.0.1:8181/ready (nothing is listening)"
        patcher = mock.patch.object(ns, "voice_state", {"capturing": True})
        patcher.start()
        self.addCleanup(patcher.stop)

        with mock.patch("alan.voice.ready", return_value=(False, note)):
            handler = _FakeHandler("/api/voice/status")
            NeonHandler.do_GET(handler)

        payload = handler.body_json()
        self.assertTrue(payload["capturing"])
        self.assertFalse(payload["ok"])


class ListenLazyStartTest(unittest.TestCase):
    def _post_listen(self, launcher, timeout=0.0):
        """POST /api/voice/listen with the desktop's AudioEngine wired in.

        The real window always sets ``ns.audio_engine`` (window_neon.py:206),
        so the test must exercise that condition: the old engine branch would
        call listen_via_engine here and hide a missing pyaudio as "".
        """
        settings = SimpleNamespace(voice=VoiceSettings(enabled=True))
        engine = mock.Mock()
        engine.acquire_cross_process_lock.return_value = True
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch.object(ns, "voice_sidecar", launcher),
            mock.patch.object(ns, "speech_output", None),
            mock.patch.object(ns, "audio_coordinator", None),
            mock.patch.object(ns, "audio_engine", engine),
            mock.patch.object(ns, "voice_state", {"capturing": False}),
            mock.patch.object(ns, "VOICE_START_TIMEOUT", timeout),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        handler = _FakeHandler("/api/voice/listen", b"{}")
        NeonHandler.do_POST(handler)
        return handler

    def test_launcher_failure_returns_a_clear_error_without_recording(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        note = "not reachable at http://127.0.0.1:8181/ready (nothing is listening)"

        with mock.patch("alan.voice.ready", return_value=(False, note)) as ready, \
                mock.patch("alan.voice.listen") as listen:
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("could not be started", payload["error"])
        ready.assert_called()
        listen.assert_not_called()

    def test_readiness_timeout_returns_a_clear_error(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = True
        note = "not reachable at http://127.0.0.1:8181/ready (nothing is listening)"

        with mock.patch("alan.voice.ready", return_value=(False, note)), \
                mock.patch("alan.voice.listen") as listen:
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertFalse(payload["ok"])
        self.assertIn("did not become ready", payload["error"])
        listen.assert_not_called()

    def test_ready_sidecar_transcript_is_returned_to_the_page(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen", return_value="hello Alan"):
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["transcript"], "hello Alan")

    def test_capture_failure_is_ok_false_with_a_real_reason(self):
        """A missing mic library must never become ok:true with ""."""
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        reason = "could not open the microphone (device 8)"

        def fail(*_args, **_kwargs):
            raise RuntimeError(reason)

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen", side_effect=fail) as listen, \
                mock.patch("alan.voice.listen_via_engine") as engine_listen:
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertFalse(payload["ok"])
        self.assertIn(reason, payload["error"])
        self.assertNotIn("transcript", payload)
        listen.assert_called_once()
        engine_listen.assert_not_called()
        self.assertFalse(ns.voice_state["capturing"])

    def test_real_silence_still_returns_ok_true_with_empty_transcript(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen", return_value=""):
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["transcript"], "")

    def test_capture_flag_is_true_during_capture_and_cleared_after(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        seen = []

        def capture(*_args, **_kwargs):
            seen.append(ns.voice_state["capturing"])
            return "hello"

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen", side_effect=capture):
            handler = self._post_listen(launcher)

        self.assertEqual(handler.status, 200)
        self.assertEqual(seen, [True])
        self.assertFalse(ns.voice_state["capturing"])


class StuckSpeakingTest(unittest.TestCase):
    def test_unexpected_speech_error_clears_is_playing(self):
        output = SpeechOutput()
        with mock.patch("alan.speech_output._say", side_effect=RuntimeError("boom")):
            output.speak("a reply")
            thread = output._thread
            self.assertIsNotNone(thread)
            thread.join(timeout=2.0)

        self.assertFalse(thread.is_alive())
        self.assertFalse(output.is_playing())


class MicUiContractTest(unittest.TestCase):
    """The browser logic checked as source so no browser is required."""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "src" / "alan" / "desktop" / "resources"
                    / "neon" / "index.html").read_text(encoding="utf-8")

    def test_status_poll_uses_get_and_shows_http_errors(self):
        self.assertIn('fetch("/api/voice/status")', self.html)
        self.assertIn('Voice status unavailable (HTTP " + r.status + ")"', self.html)
        self.assertIn("Voice status unavailable (invalid response)", self.html)

    def test_empty_transcript_shows_an_inline_message(self):
        self.assertIn('I didn\'t catch that, try again', self.html)

    def test_mic_returns_to_idle_in_all_outcomes(self):
        self.assertRegex(
            self.html,
            r"finally\s*\{[\s\S]{0,120}?setMicState\(false\);[\s\S]{0,40}?\}",
        )

    def test_first_click_can_start_a_not_yet_running_sidecar(self):
        self.assertIn("d.can_start === true", self.html)
        self.assertIn("Starting voice…", self.html)

    def test_transcript_goes_through_the_normal_send_flow(self):
        self.assertRegex(
            self.html,
            r"input\.value\s*=\s*d\.transcript;[\s\S]{0,200}?send\(\);",
        )

    def test_indicator_element_is_present_and_announced(self):
        self.assertIn('id="voiceIndicator"', self.html)
        self.assertIn('role="status"', self.html)
        self.assertIn('aria-live="polite"', self.html)

    def test_indicator_shows_every_required_phase(self):
        for text in (
            "Starting voice…",
            "Listening… speak now",
            "Processing…",
            "Heard: ",
        ):
            self.assertIn(text, self.html)
        self.assertIn('dot.className = "voice-dot"', self.html)

    def test_listening_is_driven_only_by_the_server_flag(self):
        self.assertIn("d.capturing === true", self.html)
        self.assertIn(
            'micBtn.classList.toggle("listening", listening && micCapturing);',
            self.html,
        )
        self.assertIn("setVoiceIndicator(\"Listening… speak now\", \"capturing\")", self.html)

    def test_indicator_clears_after_an_outcome(self):
        self.assertIn("setVoiceIndicator(\"\")", self.html)
        self.assertIn("if (holdMs) voiceIndicatorTimer = setTimeout(", self.html)
        self.assertIn("if (run === voiceRun) setVoiceIndicator(text, state, 5000)", self.html)

    def test_real_capture_error_is_shown_instead_of_empty_transcript(self):
        self.assertIn('d.error || "voice capture failed"', self.html)
        self.assertIn('flashVoiceOutcome(reason, "error", run)', self.html)


if __name__ == "__main__":
    unittest.main()
