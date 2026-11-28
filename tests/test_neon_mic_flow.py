"""Focused, headless tests for the Neon mic/listen path.

No microphone, audio device, HTTP server or sidecar is started. The voice
module, the sidecar lifecycle holder and the HTTP handler's transport are all
mocked; the UI contract is checked against the shipped HTML source.
"""
from __future__ import annotations

import array
import builtins
import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import whisper_recorder  # noqa: E402 -- stdlib-only at module scope
import list_audio_devices as audio_list  # noqa: E402 -- stdlib-only at module scope
import test_audio_device as audio_test  # noqa: E402 -- PyAudio only inside main()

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


def _detailed(**overrides) -> dict:
    """A speakable ``listen_via_recorder`` result, with sane defaults."""
    result = {
        "transcript": "",
        "exit_code": 0,
        "detail": "",
        "log_detail": "",
        "elapsed": 0.012,
        "below_threshold": False,
        "error": "",
    }
    result.update(overrides)
    return result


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
    def _post_listen(self, launcher, timeout=0.0, *, engine="mock",
                     speech_output=None, control_path=""):
        """POST /api/voice/listen with the desktop's AudioEngine wired in.

        The real window always sets ``ns.audio_engine`` (window_neon.py:206),
        so the default harness exercises that condition. ``engine=None``
        exercises the degraded/no-audio startup the mic button must survive.
        """
        settings = SimpleNamespace(
            voice=VoiceSettings(enabled=True, device=8, threshold=500)
        )
        if isinstance(engine, str) and engine == "mock":
            engine = mock.Mock()
            engine.acquire_cross_process_lock.return_value = True
        self.control_write = mock.Mock(return_value=True)
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch.object(ns, "voice_sidecar", launcher),
            mock.patch.object(ns, "speech_output", speech_output),
            mock.patch.object(ns, "audio_coordinator", None),
            mock.patch.object(ns, "audio_engine", engine),
            mock.patch.object(ns, "voice_state", {"capturing": False}),
            mock.patch.object(ns, "VOICE_START_TIMEOUT", timeout),
            # No real control file is created in a headless test.
            mock.patch("alan.voice.new_control_path",
                       return_value=control_path),
            mock.patch("alan.voice.write_stop_request", self.control_write),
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
                mock.patch("alan.voice.listen_via_recorder") as listen:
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
                mock.patch("alan.voice.listen_via_recorder") as listen:
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertFalse(payload["ok"])
        self.assertIn("did not become ready", payload["error"])
        listen.assert_not_called()

    def test_ready_sidecar_transcript_is_returned_to_the_page(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(transcript="hello Alan")):
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["transcript"], "hello Alan")

    def test_capture_failure_is_ok_false_with_a_real_reason(self):
        """A missing mic library must never become ok:true with ""."""
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        reason = "no microphone: could not open the microphone (device 8)"
        detail = "listening on device 8 ...\n" + reason

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(exit_code=3, detail=detail,
                                                  log_detail=reason)) as listen, \
                mock.patch("alan.voice.listen_via_engine") as engine_listen:
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"].startswith("Microphone error (exit 3):"))
        self.assertIn(reason, payload["error"])
        self.assertEqual(payload["detail"], detail)
        self.assertNotIn("transcript", payload)
        listen.assert_called_once()
        engine_listen.assert_not_called()
        self.assertFalse(ns.voice_state["capturing"])

    def test_sidecar_exit_2_gets_a_sidecar_error(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        reason = "whisper sidecar unreachable: connection refused"

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(exit_code=2, detail=reason,
                                                  log_detail=reason)):
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertFalse(payload["ok"])
        self.assertTrue(
            payload["error"].startswith("Whisper sidecar problem (exit 2):")
        )
        self.assertIn(reason, payload["error"])
        self.assertEqual(payload["detail"], reason)
        self.assertNotIn("transcript", payload)

    def test_below_threshold_exit_0_has_a_hint_naming_device_and_threshold(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        detail = (
            "listening on device 8 ...\n"
            "heard nothing: the loudest frame reached 12, and the threshold is 500"
        )

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(detail=detail,
                                                  log_detail=detail,
                                                  below_threshold=True)):
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["transcript"], "")
        self.assertIn("device 8", payload["hint"])
        self.assertIn("threshold 500", payload["hint"])
        self.assertEqual(payload["detail"], detail)

    def test_real_silence_still_returns_ok_true_with_empty_transcript(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(transcript="")):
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
            return _detailed(transcript="hello")

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder", side_effect=capture):
            handler = self._post_listen(launcher)

        self.assertEqual(handler.status, 200)
        self.assertEqual(seen, [True])
        self.assertFalse(ns.voice_state["capturing"])

    def test_engine_none_still_captures_through_the_recorder(self):
        """A missing/broken audio engine must not affect the mic button."""
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(
                               transcript="hello from the recorder")) as listen:
            handler = self._post_listen(launcher, engine=None)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["transcript"], "hello from the recorder")
        listen.assert_called_once()
        self.assertFalse(ns.voice_state["capturing"])

    def test_speaking_still_returns_409_without_recording(self):
        launcher = mock.Mock()
        speaker = mock.Mock()
        speaker.is_playing.return_value = True

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder") as listen:
            handler = self._post_listen(launcher, speech_output=speaker)

        self.assertEqual(handler.status, 409)
        self.assertIn("speaking", handler.body_json()["error"])
        listen.assert_not_called()

    def test_neon_only_limits_are_passed_to_the_recorder(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(transcript="hi")) as listen:
            self._post_listen(launcher)

        kwargs = listen.call_args.kwargs
        self.assertEqual(kwargs["max_seconds"], ns.VOICE_MAX_SECONDS)
        self.assertEqual(kwargs["no_speech_seconds"], ns.VOICE_NO_SPEECH_SECONDS)
        self.assertEqual(kwargs["control_path"], "")

    def test_pending_stop_clicked_while_starting_reaches_the_recorder(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch.object(ns, "_voice_control",
                               {"path": "", "mode": "cancel", "active": True}), \
                mock.patch.object(ns, "os"), \
                mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(cancelled=True,
                                                  exit_code=4)):
            handler = self._post_listen(
                launcher, control_path="private-control.json"
            )

        self.assertTrue(handler.body_json()["cancelled"])
        self.control_write.assert_called_with("private-control.json", "cancel")

    def test_cancelled_capture_returns_ok_true_without_a_transcript(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder",
                           return_value=_detailed(cancelled=True, exit_code=4)):
            handler = self._post_listen(launcher)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["cancelled"])
        self.assertEqual(payload["transcript"], "")
        self.assertFalse(ns.voice_state["capturing"])


class VoiceStopRouteTest(unittest.TestCase):
    """POST /api/voice/stop is a pure hand-off; no process or device is used."""

    def setUp(self):
        patchers = [
            mock.patch.object(ns, "voice_state", {"capturing": False}),
            mock.patch.object(ns, "_voice_control",
                              {"path": "", "mode": "", "active": False}),
            mock.patch("alan.voice.write_stop_request", return_value=True),
            mock.patch.object(ns, "os"),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post_stop(self, mode):
        body = json.dumps({"mode": mode}).encode("utf-8")
        handler = _FakeHandler("/api/voice/stop", body)
        NeonHandler.do_POST(handler)
        return handler

    def test_invalid_mode_is_rejected(self):
        handler = self._post_stop("pause")
        self.assertEqual(handler.status, 400)
        self.assertFalse(handler.body_json()["ok"])

    def test_stop_and_cancel_signal_the_active_capture(self):
        ns.voice_state["capturing"] = True
        for mode in ("stop", "cancel"):
            with self.subTest(mode=mode):
                ns._voice_control["path"] = "private-control.json"
                handler = self._post_stop(mode)
                self.assertEqual(handler.status, 200)
                self.assertTrue(handler.body_json()["ok"])
                self.assertEqual(handler.body_json()["mode"], mode)
                self.assertEqual(ns._voice_control["mode"], mode)

    def test_stop_during_starting_is_accepted_before_capture_exists(self):
        # "Starting voice…" is visible before the microphone opens.
        ns._voice_control["active"] = True
        ns.voice_state["capturing"] = False
        handler = self._post_stop("cancel")
        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.body_json()["ok"])
        self.assertEqual(handler.body_json()["mode"], "cancel")
        self.assertEqual(ns._voice_control["mode"], "cancel")

    def test_idle_click_says_idle_without_signalling(self):
        handler = self._post_stop("stop")
        self.assertEqual(handler.status, 200)
        self.assertTrue(handler.body_json()["idle"])
        self.assertEqual(ns._voice_control["mode"], "")


class SuspectTranscriptTest(unittest.TestCase):
    """The guard is pure; the refusal never reaches the model."""

    def test_exact_live_sentence_is_suspect(self):
        live = "I am Alan. I am Alan. I am Alan."
        self.assertTrue(ns._is_suspect_transcript(live))

    def test_normal_speech_is_not_suspect(self):
        normal = (
            "Open the settings file and show me the voice section, then "
            "summarise what the microphone device is set to. Thanks."
        )
        self.assertFalse(ns._is_suspect_transcript(normal))

    def test_repeated_single_word_is_suspect(self):
        self.assertTrue(ns._is_suspect_transcript("no no no no no"))

    def test_runaway_length_is_suspect(self):
        self.assertTrue(ns._is_suspect_transcript("word " * 250))

    def test_suspect_chat_is_refused_before_the_model_runs(self):
        text = "I am Alan. I am Alan. I am Alan."
        handler = _FakeHandler(
            "/api/chat", json.dumps({"message": text}).encode("utf-8")
        )
        with mock.patch.object(ns, "_chat_response",
                               side_effect=AssertionError("sent to model")) as chat, \
                mock.patch.object(ns, "_log_suspect_transcript") as log:
            NeonHandler.do_POST(handler)

        payload = handler.body_json()
        self.assertEqual(handler.status, 200)
        self.assertTrue(payload["suspect"])
        self.assertEqual(payload["reply"], ns.SUSPECT_TRANSCRIPT_MESSAGE)
        self.assertEqual(payload["detail"], text[:200])
        chat.assert_not_called()
        log.assert_called_once_with(len(text))


class RecorderCaptureFunctionTest(unittest.TestCase):
    """listen_via_recorder is mock-only: no process, device or socket."""

    def test_runs_recorder_with_pipes_and_returns_diagnostics(self):
        from alan import voice as voice_mod

        settings = VoiceSettings(
            enabled=True, device=8, threshold=500, max_seconds=12.0
        )
        stderr = (
            "listening on device 8 ...\n"
            "heard nothing: the loudest frame reached 12, "
            "and the threshold is 500\n"
        )
        process = mock.Mock()
        process.communicate.return_value = ("hello Alan\n", stderr)
        process.returncode = 0
        popen = mock.Mock(return_value=process)
        result = voice_mod.listen_via_recorder(settings, popen=popen)

        args, kwargs = popen.call_args
        self.assertEqual(args[0], voice_mod.recorder_command(settings))
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)
        self.assertTrue(kwargs["text"])
        self.assertNotIn("timeout", kwargs)  # communicate() owns the budget
        process.communicate.assert_called_once()
        self.assertEqual(result["transcript"], "hello Alan")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("device 8", result["detail"])
        self.assertIn("threshold is 500", result["log_detail"])
        self.assertTrue(result["below_threshold"])
        self.assertFalse(result["cancelled"])
        self.assertFalse(result["error"])
        self.assertGreaterEqual(result["elapsed"], 0.0)

    def test_control_path_and_limits_are_passed_to_the_command(self):
        from alan import voice as voice_mod

        settings = VoiceSettings(enabled=True, max_seconds=60.0)
        process = mock.Mock()
        process.communicate.return_value = ("hi\n", "")
        process.returncode = 0
        popen = mock.Mock(return_value=process)
        voice_mod.listen_via_recorder(
            settings,
            popen=popen,
            control_path="private-control.json",
            max_seconds=30.0,
            no_speech_seconds=10.0,
        )

        command = popen.call_args.args[0]
        self.assertEqual(command, voice_mod.recorder_command(
            settings,
            max_seconds=30.0,
            no_speech_seconds=10.0,
            control_path="private-control.json",
        ))
        self.assertEqual(command[command.index("--max-seconds") + 1], "30.0")
        self.assertEqual(
            command[command.index("--no-speech-seconds") + 1], "10.0"
        )
        self.assertEqual(
            command[command.index("--control-file") + 1], "private-control.json"
        )

    def test_cancel_exit_discards_the_transcript(self):
        from alan import voice as voice_mod

        process = mock.Mock()
        process.communicate.return_value = ("should not be used\n", "cancelled")
        process.returncode = voice_mod.RECORDER_EXIT_CANCELLED
        result = voice_mod.listen_via_recorder(
            VoiceSettings(enabled=True), popen=mock.Mock(return_value=process)
        )

        self.assertTrue(result["cancelled"])
        self.assertEqual(result["transcript"], "")
        self.assertFalse(result["below_threshold"])
        self.assertEqual(result["exit_code"], 4)

    def test_write_stop_request_only_accepts_stop_and_cancel(self):
        from alan import voice as voice_mod

        with TemporaryDirectory() as root:
            path = str(Path(root) / "control.json")
            self.assertTrue(voice_mod.write_stop_request(path, "stop"))
            self.assertEqual(json.loads(Path(path).read_text()), {"mode": "stop"})
            self.assertTrue(voice_mod.write_stop_request(path, "cancel"))
            self.assertEqual(json.loads(Path(path).read_text()), {"mode": "cancel"})
            self.assertFalse(voice_mod.write_stop_request(path, "pause"))
            self.assertEqual(json.loads(Path(path).read_text()), {"mode": "cancel"})


class RecorderLevelTest(unittest.TestCase):
    """Drive whisper_recorder.main() with fake devices; no audio or socket."""

    @staticmethod
    def _frame(peak: int) -> bytes:
        return int(peak).to_bytes(2, "little", signed=True)

    class FakeStream:
        def __init__(self, frames):
            self.frames = list(frames)

        def read(self, _size, exception_on_overflow=False):
            if not self.frames:
                raise AssertionError("read() called after frames ran out")
            return self.frames.pop(0)

        def close(self):
            pass

    class FakeWS:
        def __init__(self, finals):
            self.finals = list(finals)
            self.sent = []

        def send(self, data, **_kwargs):
            self.sent.append(data)

        def recv(self):
            if self.finals:
                return json.dumps({
                    "is_partial": False,
                    "data": {"text": self.finals.pop(0)},
                })
            # End the reader cleanly so main()'s flush wait does not stall.
            raise ConnectionError("reader closed")

        def close(self):
            pass

    def _run_main(self, frames, *, finals=(), threshold=500, cancel=False):
        total = len(frames)
        ws = self.FakeWS(finals)
        stream = self.FakeStream(frames)

        class FakeDetector:
            def __init__(self, threshold_, *_args):
                self.threshold = threshold_
                self.speech_seen = False
                self.calls = 0

            def feed(self, peak, _frame_ms):
                self.calls += 1
                if peak >= self.threshold:
                    self.speech_seen = True
                return self.calls >= total

        class FakeWSClosed(Exception):
            pass

        fake_module = SimpleNamespace(
            ABNF=SimpleNamespace(OPCODE_BINARY=1),
            WebSocketTimeoutException=TimeoutError,
            WebSocketException=FakeWSClosed,
            create_connection=lambda *_args, **_kwargs: ws,
        )
        stderr = io.StringIO()
        stdout = io.StringIO()
        with mock.patch.dict("sys.modules", {"websocket": fake_module}), \
                mock.patch.object(
                    whisper_recorder, "check_ready",
                    return_value={"protocol_version": 1, "models": ["tiny.en.pt"]},
                ), \
                mock.patch.object(
                    whisper_recorder, "_open_stream", return_value=(mock.Mock(), stream, 8)
                ), \
                mock.patch.object(whisper_recorder, "SilenceDetector", FakeDetector), \
                mock.patch.object(
                    whisper_recorder, "stop_request",
                    return_value="cancel" if cancel else "",
                ), \
                contextlib.redirect_stderr(stderr), \
                contextlib.redirect_stdout(stdout):
            code = whisper_recorder.main([
                "--url", "ws://127.0.0.1:8181/ws",
                "--model", "tiny.en.pt",
                "--device", "8",
                "--threshold", str(threshold),
                "--max-seconds", "30",
            ])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_silence_gate_discards_final_text_and_reports_zero_speech_frames(self):
        code, out, err = self._run_main(
            [self._frame(12), self._frame(40)],
            finals=["I am Alan. I am Alan. I am Alan."],
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("heard nothing: the loudest frame reached 40", err)
        self.assertIn(
            "level: peak=40 threshold=500 speech_frames=0 frames=2 device=8",
            err,
        )
        self.assertIn("listening on device 8 ...", err)

    def test_speech_frames_preserve_the_final_transcript(self):
        code, out, err = self._run_main(
            [self._frame(700), self._frame(20)], finals=["hello Alan"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, "hello Alan\n")
        self.assertIn(
            "level: peak=700 threshold=500 speech_frames=1 frames=2 device=8",
            err,
        )
        self.assertNotIn("heard nothing:", err)

    def test_cancel_still_discards_the_transcript(self):
        code, out, err = self._run_main(
            [self._frame(700)], finals=["hello"], cancel=True
        )
        self.assertEqual(code, whisper_recorder.EXIT_CANCELLED)
        self.assertEqual(out, "")
        self.assertIn("cancelled; nothing was sent", err)
        self.assertIn(
            "level: peak=0 threshold=500 speech_frames=0 frames=0 device=8",
            err,
        )

    def test_level_line_includes_rms_dc_and_clipped_frames(self):
        code, out, err = self._run_main([self._frame(12), self._frame(40)])
        self.assertEqual(code, 0)
        self.assertIn(
            "level: peak=40 threshold=500 speech_frames=0 frames=2 device=8 "
            "rms=26 dc=26 clipped_frames=0",
            err,
        )
        self.assertIn("listening on device 8 ... channels=1 rate=16000", err)

    def test_full_scale_frame_counts_as_clipped(self):
        code, out, err = self._run_main([self._frame(32700)])
        self.assertEqual(code, 0)
        self.assertIn("rms=32700 dc=32700 clipped_frames=1", err)


class RecorderTimingUnchangedTest(unittest.TestCase):
    """No-speech and hard-stop caps keep their original boundaries."""

    def test_no_speech_cap_still_ends_a_silent_turn(self):
        clock = iter([0.0, 0.0, 3.0, 11.0])
        fake_time = SimpleNamespace(monotonic=lambda: next(clock))
        with mock.patch.object(whisper_recorder, "time", fake_time):
            detector = whisper_recorder.SilenceDetector(500, 1200, 30.0, 10.0)
            self.assertFalse(detector.feed(0, 64.0))
            self.assertFalse(detector.feed(0, 64.0))
            self.assertTrue(detector.feed(0, 64.0))

    def test_max_seconds_cap_still_ends_any_turn(self):
        clock = iter([0.0, 31.0])
        fake_time = SimpleNamespace(monotonic=lambda: next(clock))
        with mock.patch.object(whisper_recorder, "time", fake_time):
            detector = whisper_recorder.SilenceDetector(500, 1200, 30.0)
            self.assertTrue(detector.feed(0, 64.0))


class MicLevelPassThroughTest(unittest.TestCase):
    """Recorder level lines (old and new) survive parsing and the JSON boundary."""

    LEVEL = {
        "peak": 120, "threshold": 500,
        "speech_frames": 3, "frames": 40, "device": 8,
        "rms": 84, "dc": -3, "clipped_frames": 2,
    }
    OLD_LEVEL_LINE = (
        "level: peak=120 threshold=500 speech_frames=3 frames=40 device=8"
    )
    LEVEL_LINE = OLD_LEVEL_LINE + " rms=84 dc=-3 clipped_frames=2"

    def _result(self, stderr, *, stdout="hello", returncode=0):
        from alan import voice as voice_mod

        process = mock.Mock()
        process.communicate.return_value = (stdout, stderr)
        process.returncode = returncode
        return voice_mod.listen_via_recorder(
            VoiceSettings(enabled=True, device=8, threshold=500),
            popen=mock.Mock(return_value=process),
        )

    def test_new_level_line_is_parsed_into_the_recorder_diagnostics(self):
        result = self._result("listening on device 8 ...\n" + self.LEVEL_LINE + "\n")
        self.assertEqual(result["level"], self.LEVEL)

    def test_old_level_line_is_still_parsed_with_zeroed_new_keys(self):
        result = self._result(self.OLD_LEVEL_LINE + "\n")
        expected = dict(self.LEVEL, rms=0, dc=0, clipped_frames=0)
        self.assertEqual(result["level"], expected)

    def test_missing_level_line_keeps_the_shape_from_settings(self):
        result = self._result("")
        self.assertEqual(result["level"], {
            "peak": 0, "threshold": 500,
            "speech_frames": 0, "frames": 0, "device": 8,
            "rms": 0, "dc": 0, "clipped_frames": 0,
        })

    def test_cancel_result_still_carries_a_level(self):
        result = self._result(self.LEVEL_LINE, stdout="ignored", returncode=4)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["level"], self.LEVEL)

    def test_below_threshold_uses_the_recorders_silence_facts(self):
        cases = (
            (self.LEVEL_LINE, "hello", False),
            ("level: peak=40 threshold=500 speech_frames=0 frames=2 device=8",
             "", True),
            ("heard nothing: the loudest frame reached 12, and the threshold is 500",
             "", True),
            ("", "hello", False),
        )
        for stderr, stdout, expected in cases:
            with self.subTest(stderr=stderr[:40], stdout=stdout):
                self.assertEqual(
                    self._result(stderr, stdout=stdout)["below_threshold"],
                    expected,
                )


class StreamRateWarningTest(unittest.TestCase):
    """A rate mismatch in the recorder detail reaches Show details."""

    SETTINGS = VoiceSettings(enabled=True, device=8, threshold=500)
    LEVEL = {
        "peak": 120, "threshold": 500, "speech_frames": 3,
        "frames": 40, "device": 8, "rms": 84, "dc": -3,
        "clipped_frames": 2,
    }

    def test_wrong_stream_rate_gets_a_warning(self):
        detailed = {
            "level": dict(self.LEVEL),
            "detail": "listening on device 8 ... channels=2 rate=48000",
        }
        level = ns._voice_level_from_details(detailed, self.SETTINGS)
        self.assertEqual(level["rate"], 48000)
        self.assertIn("16 kHz", level["rate_warning"])

    def test_expected_rate_has_no_warning(self):
        detailed = {
            "level": dict(self.LEVEL),
            "detail": "listening on device 8 ... channels=1 rate=16000",
        }
        level = ns._voice_level_from_details(detailed, self.SETTINGS)
        self.assertEqual(level["rate"], 16000)
        self.assertEqual(level["rate_warning"], "")


class EmptyTranscriptHintTest(ListenLazyStartTest):
    """An empty transcript has three honest explanations, not one false one."""

    def _listen(self, level, *, below_threshold=False, **overrides):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        overrides.setdefault("transcript", "")
        result = _detailed(
            level=level, below_threshold=below_threshold, **overrides
        )
        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder", return_value=result):
            handler = self._post_listen(launcher)
        payload = handler.body_json()
        self.assertEqual(payload["level"], level)
        return payload

    def test_zero_speech_frames_keeps_the_below_threshold_hint(self):
        level = {
            "peak": 40, "threshold": 500, "speech_frames": 0,
            "frames": 20, "device": 8, "rms": 30, "dc": 4,
            "clipped_frames": 0,
        }
        payload = self._listen(level, below_threshold=True)
        self.assertEqual(payload["transcript"], "")
        self.assertEqual(payload["hint"], (
            "Heard nothing above the noise threshold - the microphone may be "
            "muted, too quiet, or not the one you are speaking into "
            "(loudest 40, device 8, threshold 500)"
        ))

    def test_sound_without_words_gets_the_speak_closer_hint(self):
        level = {
            "peak": 120, "threshold": 500, "speech_frames": 2,
            "frames": 20, "device": 8, "rms": 70, "dc": -2,
            "clipped_frames": 0,
        }
        payload = self._listen(level)
        self.assertEqual(payload["hint"], (
            "Sound was detected (loudest 120) but no words were recognised - "
            "try speaking closer and a little louder."
        ))
        self.assertNotIn("below the noise threshold", payload["hint"])

    def test_full_scale_wins_even_with_zero_speech_frames(self):
        level = {
            "peak": 32768, "threshold": 500, "speech_frames": 0,
            "frames": 20, "device": 8, "rms": 12000, "dc": 9,
            "clipped_frames": 5,
        }
        payload = self._listen(level)
        self.assertEqual(payload["hint"], (
            "The microphone signal is at full scale (loudest 32768). "
            "The input may be distorted or the wrong device is selected - "
            "open Voice diagnostics and click List microphones."
        ))
        self.assertNotIn("below the noise threshold", payload["hint"])

    def test_non_empty_transcript_has_no_empty_transcript_hint(self):
        level = {
            "peak": 32768, "threshold": 500, "speech_frames": 4,
            "frames": 20, "device": 8, "rms": 12000, "dc": 9,
            "clipped_frames": 5,
        }
        payload = self._listen(level, transcript="hello Alan")
        self.assertEqual(payload["transcript"], "hello Alan")
        self.assertNotIn("hint", payload)


class ListenLevelPayloadTest(ListenLazyStartTest):
    """Every /api/voice/listen outcome carries the same level object."""

    LEVEL = {
        "peak": 120, "threshold": 500,
        "speech_frames": 3, "frames": 40, "device": 8,
        "rms": 84, "dc": -3, "clipped_frames": 2,
    }

    def _listen(self, **overrides):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        result = _detailed(level=self.LEVEL, **overrides)
        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder", return_value=result), \
                mock.patch.object(ns, "_voice_last_level", None):
            handler = self._post_listen(launcher)
        return handler.body_json()

    def test_level_is_present_on_success_empty_error_cancel_and_suspect(self):
        cases = (
            {},
            {"transcript": ""},
            {"exit_code": 3, "error": "no microphone"},
            {"cancelled": True, "exit_code": 4},
            {"transcript": "I am Alan. I am Alan. I am Alan."},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(self._listen(**overrides)["level"], self.LEVEL)

    def test_suspect_listen_result_is_blocked_without_a_transcript(self):
        text = "I am Alan. I am Alan. I am Alan."
        payload = self._listen(transcript=text)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["suspect"])
        self.assertEqual(payload["transcript"], "")
        self.assertEqual(payload["detail"], text[:200])
        self.assertEqual(payload["level"], self.LEVEL)

    def test_last_level_is_exposed_on_the_diagnostics_route(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        with TemporaryDirectory() as tmp:
            with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                    mock.patch("alan.voice.listen_via_recorder",
                               return_value=_detailed(level=self.LEVEL)), \
                    mock.patch.object(ns, "_voice_last_level", None), \
                    mock.patch.object(ns, "HOME", Path(tmp)):
                self._post_listen(launcher)
                diag = _FakeHandler("/api/voice/diagnostics")
                NeonHandler.do_GET(diag)
        self.assertEqual(diag.body_json()["last_level"], self.LEVEL)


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

    def test_hint_is_preferred_over_error_for_the_indicator(self):
        self.assertIn('d.hint || d.error ||', self.html)

    def test_detail_is_shown_in_a_collapsible_element_using_text_content(self):
        self.assertIn('id="voiceDetails"', self.html)
        self.assertIn("<summary>Show details</summary>", self.html)
        self.assertIn("if (detail) parts.push(String(detail).slice(0, 4000))", self.html)
        self.assertIn(r'text.textContent = parts.join("\n");', self.html)
        self.assertIn("showVoiceDetail(d.detail)", self.html)

    def test_below_threshold_warning_is_yellow_and_held_for_eight_seconds(self):
        self.assertIn('setVoiceIndicator(text, "warning", 8000)', self.html)
        self.assertIn(".voice-indicator.warning { color: #facc15; }", self.html)

    def test_diagnostics_panel_fetches_the_read_only_route(self):
        self.assertIn('fetch("/api/voice/diagnostics")', self.html)
        self.assertIn('id="voiceDiagnostics"', self.html)

    def test_stop_and_cancel_controls_exist_and_hide_on_idle(self):
        for text in (
            'id="voiceControls"',
            'id="voiceStopBtn"',
            'id="voiceCancelBtn"',
            'fetch("/api/voice/stop"',
            'if (micListening) requestVoiceStop("stop")',
            'setVoiceControls(false);',
        ):
            self.assertIn(text, self.html)

    def test_cancel_never_enters_the_send_flow(self):
        self.assertIn('if (d.cancelled === true) {', self.html)
        self.assertIn('const reason = "Cancelled — nothing was sent";', self.html)

    def test_suspect_reply_is_displayed_with_its_detail(self):
        self.assertIn('if (d.suspect === true) {', self.html)
        self.assertIn('showVoiceDetail(d.detail || "");', self.html)
        self.assertIn(
            'd.reply || "That sounded like background noise, try again"',
            self.html,
        )


    def test_level_is_shown_in_details_and_diagnostics(self):
        for text in (
            "let lastVoiceLevel = null;",
            "formatVoiceLevel(lastVoiceLevel)",
            "Mic level: loudest ",
            r', rms " + level.rms',
            r', dc " + level.dc',
            r', clipped frames " + level.clipped_frames',
            "level.rate_warning",
            "lastVoiceLevel = d.level || null;",
            "formatVoiceLevel(d.last_level)",
            "no listen attempt yet",
        ):
            self.assertIn(text, self.html)

    def test_device_list_button_renders_a_plain_readable_list(self):
        for text in (
            'id="listAudioDevicesBtn"',
            ">List microphones</button>",
            'id="voiceDevicesBody"',
            'fetch("/api/voice/devices")',
            'if (micListening)',
            'marks.push("INPUT")',
            'marks.push("CURRENT")',
            "Copy this device list back",
        ):
            self.assertIn(text, self.html)

    def test_per_device_test_and_use_controls_are_present(self):
        for text in (
            'fetch("/api/voice/test-device"',
            'body: JSON.stringify({ index: index })',
            'Testing index " + index + " for 3 seconds (up to 20s to finish) - speak normally now..."',
            "clipped samples ",
            "WARNING: not a 16 kHz mono stream",
            "Native retry is informational only",
            "Use this microphone",
            'fetch("/api/voice/use-device"',
            "supports_16k_mono=",
            "Native retry",
            "per-second peaks [",
            "syncMicTestButtons()",
            "voiceMicTestRunning",
        ):
            self.assertIn(text, self.html)

    def test_test_buttons_disable_during_a_test_or_a_listen(self):
        self.assertIn(
            "row.testBtn.disabled = voiceMicTestRunning || micListening;",
            self.html,
        )
        self.assertIn("syncMicTestButtons();", self.html)
        self.assertRegex(self.html, r"function setMicState\([\s\S]{0,600}?syncMicTestButtons\(\)")
        self.assertRegex(self.html, r"finally\s*\{[\s\S]{0,160}?voiceMicTestRunning = false;")

    def test_system_messages_are_neutral_not_blue_user_bubbles(self):
        self.assertIn(".msg.system { justify-content: center; }", self.html)
        self.assertIn('role === "system" ? "system" : "alan"', self.html)
        self.assertIn('addMsg("system", "[voice] " + text, nowTime(), false)', self.html)
        self.assertIn('addMsg("system", d.reply ||', self.html)

    def test_suspect_result_never_shows_a_green_heard_line(self):
        block = self.html.split("if (d.suspect === true) {", 1)[1]
        block = block.split("if (r.status === 409)", 1)[0]
        self.assertNotIn("Heard: ", block)
        self.assertIn("flashVoiceWarning(reason, run)", block)
        self.assertIn('showVoiceDetail(d.detail || "")', block)

    def test_stopping_indicator_counts_seconds_and_always_clears(self):
        self.assertIn('setVoiceIndicator(label + " 0s", "processing")', self.html)
        self.assertIn(
            'setVoiceIndicator(label + " " + seconds + "s", "processing")',
            self.html,
        )
        self.assertIn("voiceStopTimer = setInterval(", self.html)
        self.assertRegex(self.html, r"finally\s*\{[\s\S]{0,80}?clearStopTimer\(\)")


class GroqModelIdScopeTest(unittest.TestCase):
    """Only the retired Groq model id may change in settings.toml."""

    def test_retired_model_id_is_replaced_without_touching_other_fields(self):
        text = (ROOT / "config" / "settings.toml").read_text(encoding="utf-8")
        self.assertIn('model = "openai/gpt-oss-20b"', text)
        self.assertNotIn('llama-3.1-8b-instant', text)
        self.assertNotIn('llama-3.3-70b-versatile', text)
        self.assertIn('base_url = "https://api.groq.com/openai/v1"', text)
        self.assertIn('priority = 0', text)


class VoiceDiagnosticsRouteTest(unittest.TestCase):
    """GET /api/voice/diagnostics is facts only: no mic, no sidecar, no secrets."""

    def test_diagnostics_never_listens_starts_a_sidecar_or_imports_pyaudio(self):
        from alan.config import VoiceSettings as Settings

        fake_key = "sk-DIAGNOSTIC-SECRET-DO-NOT-LEAK"
        settings = SimpleNamespace(voice=Settings(
            enabled=True, api_key=fake_key, base_url="http://127.0.0.1:8181"
        ))
        launcher = mock.Mock()
        listen = mock.Mock()
        listen_via_recorder = mock.Mock()
        real_import = builtins.__import__
        imported = []

        def guarded_import(name, *args, **kwargs):
            imported.append(name)
            return real_import(name, *args, **kwargs)

        with TemporaryDirectory() as tmp:
            patchers = [
                mock.patch.object(NeonHandler, "alan", object()),
                mock.patch.object(ns, "HOME", Path(tmp)),
                mock.patch.object(ns, "load_settings", return_value=settings),
                mock.patch.object(ns, "voice_sidecar", launcher),
                mock.patch("alan.voice.ready", return_value=(True, "ready")),
                mock.patch("alan.voice.listen", new=listen),
                mock.patch("alan.voice.listen_via_recorder", new=listen_via_recorder),
                mock.patch("builtins.__import__", side_effect=guarded_import),
            ]
            for patcher in patchers:
                patcher.start()
                self.addCleanup(patcher.stop)
            handler = _FakeHandler("/api/voice/diagnostics")
            NeonHandler.do_GET(handler)

        payload = handler.body_json()
        body = handler.wfile.getvalue().decode("utf-8")
        self.assertEqual(handler.status, 200)
        for key in ("recorder_settings", "recorder_files", "websocket_url",
                    "sidecar", "sidecar_log"):
            self.assertIn(key, payload)
        listen.assert_not_called()
        listen_via_recorder.assert_not_called()
        launcher.start_voice_sidecar.assert_not_called()
        self.assertFalse(
            any(name == "pyaudio" or name.startswith("pyaudio.")
                for name in imported)
        )
        self.assertNotIn(fake_key, body)

    def test_diagnostics_redacts_credentials_in_the_sidecar_note(self):
        from alan.config import VoiceSettings as Settings

        settings = SimpleNamespace(voice=Settings(enabled=True))
        note = "api_key=sk-NOTE-LEAK-1234 not reachable"
        with TemporaryDirectory() as tmp:
            patchers = [
                mock.patch.object(NeonHandler, "alan", object()),
                mock.patch.object(ns, "HOME", Path(tmp)),
                mock.patch.object(ns, "load_settings", return_value=settings),
                mock.patch("alan.voice.ready", return_value=(False, note)),
            ]
            for patcher in patchers:
                patcher.start()
                self.addCleanup(patcher.stop)
            handler = _FakeHandler("/api/voice/diagnostics")
            NeonHandler.do_GET(handler)

        body = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("sk-NOTE-LEAK-1234", note)  # sanity: the raw note has it
        self.assertNotIn("sk-NOTE-LEAK-1234", body)
        self.assertIn("api_key=***", body)


class VoiceDevicesRouteTest(unittest.TestCase):
    """GET /api/voice/devices uses a mocked, short, click-only subprocess."""

    def _prepare_home(self, root: Path) -> None:
        python_dir = root / "env" / "whisper" / "python"
        python_dir.mkdir(parents=True)
        (python_dir / "python.exe").write_text("stub", encoding="utf-8")
        src_dir = root / "src"
        src_dir.mkdir()
        (src_dir / "list_audio_devices.py").write_text("stub", encoding="utf-8")

    def _get(self, completed=None, *, capturing=False, active=False,
             run_side_effect=None):
        settings = SimpleNamespace(
            voice=VoiceSettings(enabled=True, device=8, threshold=500)
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._prepare_home(root)
            patchers = [
                mock.patch.object(ns, "HOME", root),
                mock.patch.object(ns, "load_settings", return_value=settings),
                mock.patch.object(ns, "voice_state", {"capturing": capturing}),
                mock.patch.object(ns, "_voice_control", {
                    "path": "", "mode": "", "active": active,
                }),
            ]
            for patcher in patchers:
                patcher.start()
                self.addCleanup(patcher.stop)
            with mock.patch.object(
                ns.subprocess, "run",
                return_value=completed,
                side_effect=run_side_effect,
            ) as run:
                handler = _FakeHandler("/api/voice/devices")
                NeonHandler.do_GET(handler)
        return handler, run

    def test_success_returns_a_readable_list_and_uses_the_whisper_interpreter(self):
        devices = [
            {"index": 0, "name": " speakers ", "maxInputChannels": 0,
             "defaultSampleRate": 48000.0, "default_input": False},
            {"index": 8, "name": "USB mic", "maxInputChannels": 1,
             "defaultSampleRate": 16000.0, "default_input": True},
        ]
        completed = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout=json.dumps({"ok": True, "devices": devices,
                               "default_input": 8}),
            stderr="",
        )
        handler, run = self._get(completed=completed)

        self.assertEqual(handler.status, 200)
        payload = handler.body_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["devices"], devices)
        self.assertEqual(payload["configured_device"], 8)
        self.assertIn("Copy this device list back", payload["message"])

        argv, kwargs = run.call_args
        self.assertEqual(Path(argv[0][0]).name, "python.exe")
        self.assertIn("env\\whisper\\python", argv[0][0])
        self.assertEqual(Path(argv[0][1]).name, "list_audio_devices.py")
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertEqual(kwargs["timeout"], ns.VOICE_DEVICES_TIMEOUT)
        self.assertFalse(kwargs["check"])

    def test_timeout_returns_a_clear_error(self):
        handler, run = self._get(
            run_side_effect=subprocess.TimeoutExpired(cmd="list", timeout=10)
        )
        self.assertEqual(handler.status, 200)
        payload = handler.body_json()
        self.assertFalse(payload["ok"])
        self.assertIn("timed out after 10 seconds", payload["error"])
        run.assert_called_once()

    def test_failure_returns_the_stderr_reason(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="no PyAudio"
        )
        handler, _run = self._get(completed=completed)
        self.assertFalse(handler.body_json()["ok"])
        self.assertIn("no PyAudio", handler.body_json()["error"])

    def test_recording_in_progress_refuses_before_starting_a_process(self):
        handler, run = self._get(capturing=True)
        self.assertFalse(handler.body_json()["ok"])
        self.assertIn("recording is in progress", handler.body_json()["message"])
        run.assert_not_called()

    def test_live_listen_request_also_refuses_device_listing(self):
        handler, run = self._get(active=True)
        self.assertFalse(handler.body_json()["ok"])
        self.assertIn("recording is in progress", handler.body_json()["message"])
        run.assert_not_called()


class VoiceOutcomeLoggingTest(ListenLazyStartTest):
    """Reuse the listen harness; assert one structured log line per attempt."""

    def test_successful_capture_logs_one_line_without_transcript_text(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        result = _detailed(transcript="SECRET TRANSCRIPT TEXT", elapsed=0.25)

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder", return_value=result), \
                self.assertLogs("alan.desktop.neon", level="INFO") as captured:
            self._post_listen(launcher)

        self.assertEqual(len(captured.records), 1)
        line = captured.output[0]
        self.assertIn("result=transcript", line)
        self.assertIn("exit=0", line)
        self.assertIn("elapsed=0.250s", line)
        self.assertIn("device=8", line)
        self.assertIn("threshold=500", line)
        self.assertNotIn("SECRET TRANSCRIPT TEXT", line)

    def test_error_capture_logs_one_warning_with_redacted_detail(self):
        launcher = mock.Mock()
        launcher.start_voice_sidecar.return_value = False
        detail = "no microphone: api_key=sk-SECRET-1234 device 8"
        result = _detailed(exit_code=3, detail=detail, log_detail=detail,
                           elapsed=1.5)

        with mock.patch("alan.voice.ready", return_value=(True, "ready")), \
                mock.patch("alan.voice.listen_via_recorder", return_value=result), \
                self.assertLogs("alan.desktop.neon", level="WARNING") as captured:
            self._post_listen(launcher)

        self.assertEqual(len(captured.records), 1)
        self.assertEqual(captured.records[0].levelname, "WARNING")
        line = captured.output[0]
        self.assertIn("result=error", line)
        self.assertIn("exit=3", line)
        self.assertIn("api_key=***", line)
        self.assertNotIn("sk-SECRET-1234", line)


class SidecarLogCaptureTest(unittest.TestCase):
    """The sidecar's own stdout/stderr must reach a real, timestamped log."""

    def _run_start(self, tmp_path, *, fail_log_open=False):
        from alan.desktop import window_neon as wn

        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / "env" / "whisper" / "python").mkdir(parents=True,
                                                         exist_ok=True)
        (tmp_path / "scripts" / "whisper-serve.ps1").write_text("")
        (tmp_path / "env" / "whisper" / "python" / "python.exe").write_text("")

        fake_self = SimpleNamespace(_voice_proc=None, _voice_job=None,
                                    _voice_log=None)
        fake_proc = SimpleNamespace(pid=4321)
        target = str(tmp_path / "data" / "logs" / "whisper-sidecar.log")
        real_open = builtins.open

        def guarded_open(file, *args, **kwargs):
            if fail_log_open and str(file) == target:
                raise OSError("simulated log-open failure")
            return real_open(file, *args, **kwargs)

        with mock.patch.object(wn, "HOME", tmp_path), \
                mock.patch.object(wn, "ctypes") as ctypes_mock, \
                mock.patch.object(wn.subprocess, "Popen",
                                  return_value=fake_proc) as popen, \
                mock.patch("builtins.open", side_effect=guarded_open):
            ctypes_mock.windll.kernel32.CreateJobObjectW.return_value = 0
            with self.assertLogs("alan.desktop", level="INFO") as captured:
                started = wn.AlanNeonWindow.start_voice_sidecar(fake_self)

        return started, popen, fake_self, "\n".join(captured.output)

    def test_stdout_stderr_go_to_a_timestamped_log_file(self):
        with TemporaryDirectory() as tmp:
            started, popen, fake_self, logs = self._run_start(Path(tmp))
            try:
                self.assertTrue(started)
                log_path = Path(tmp) / "data" / "logs" / "whisper-sidecar.log"
                self.assertTrue(log_path.is_file())
                content = log_path.read_text(encoding="utf-8")
                self.assertRegex(
                    content, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} sidecar start"
                )
                kwargs = popen.call_args.kwargs
                self.assertIs(kwargs["stdout"], fake_self._voice_log)
                self.assertIs(kwargs["stderr"], fake_self._voice_log)
                self.assertIn("pid=4321", logs)
                self.assertIn("whisper-serve.ps1", logs)
            finally:
                # The window keeps this handle open for the sidecar's lifetime;
                # close it here so Windows lets the temp dir be removed.
                if fake_self._voice_log is not None:
                    fake_self._voice_log.close()

    def test_log_open_failure_degrades_to_devnull(self):
        with TemporaryDirectory() as tmp:
            started, popen, fake_self, _logs = self._run_start(
                Path(tmp), fail_log_open=True
            )
            self.assertTrue(started)
            kwargs = popen.call_args.kwargs
            self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            self.assertIsNone(fake_self._voice_log)


class Support16kMonoMetadataTest(unittest.TestCase):
    """Only PyAudio metadata is queried; no stream is ever opened."""

    def test_true_false_and_raised_queries_have_distinct_values(self):
        class FakeAudio:
            def __init__(self, outcome):
                self.outcome = outcome
                self.calls = []

            def is_format_supported(self, **kwargs):
                self.calls.append(kwargs)
                if isinstance(self.outcome, Exception):
                    raise self.outcome
                return self.outcome

            def open(self, **_kwargs):  # pragma: no cover - must never be used
                raise AssertionError("is_format_supported must not open a stream")

        pyaudio = SimpleNamespace(paInt16=8)
        for outcome, expected in ((True, True), (False, False),
                                  (ValueError("unsupported"), None)):
            with self.subTest(outcome=outcome):
                audio = FakeAudio(outcome)
                self.assertEqual(
                    audio_list._supports_16k_mono(audio, pyaudio, 8), expected
                )
                self.assertEqual(audio.calls, [{
                    "rate": audio_list.SAMPLE_RATE,
                    "input_device": 8,
                    "input_channels": 1,
                    "input_format": 8,
                }])


class TestAudioDeviceScriptTest(unittest.TestCase):
    """The child script is exercised with fake streams, never a real device."""

    class FakeStream:
        def __init__(self, data: bytes):
            self.data = data
            self.stopped = False
            self.closed = False

        def read(self, _frames, exception_on_overflow=False):
            return self.data

        def stop_stream(self):
            self.stopped = True

        def close(self):
            self.closed = True

    class FakeAudio:
        def __init__(self, data: bytes, *, native_only=False):
            self.data = data
            self.native_only = native_only
            self.info = {
                "name": "  USB test mic  ",
                "maxInputChannels": 2,
                "defaultSampleRate": 48000.0,
            }
            self.open_calls = []
            self.streams = []
            self.terminated = False

        def get_device_info_by_index(self, index):
            assert index == 8
            return self.info

        def open(self, **kwargs):
            self.open_calls.append(kwargs)
            if self.native_only and len(self.open_calls) == 1:
                raise OSError("16 kHz mono unavailable")
            stream = TestAudioDeviceScriptTest.FakeStream(self.data)
            self.streams.append(stream)
            return stream

        def terminate(self):
            self.terminated = True

    @staticmethod
    def _pcm() -> bytes:
        return array.array("h", [100, -200, 32700, 50]).tobytes()

    def test_meter_reports_peak_rms_dc_and_clipped_frames(self):
        meter = audio_test._Meter(1.0)
        meter.add(self._pcm(), time.monotonic())
        peak, rms, dc = meter.finish()
        self.assertEqual(peak, 32700)
        self.assertEqual(dc, int(round((100 - 200 + 32700 + 50) / 4)))
        self.assertGreater(rms, 0)
        self.assertEqual(meter.frames, 1)
        self.assertEqual(meter.total_samples, 4)
        self.assertEqual(meter.clipped_frames, 1)
        self.assertEqual(meter.clipped_samples, 1)
        self.assertEqual(len(meter.peaks_per_second), 1)

    def test_sample_clipping_is_counted_even_when_only_one_sample_clips(self):
        pcm = array.array("h", [1] * 127 + [32700]).tobytes()
        meter = audio_test._Meter(1.0)
        meter.add(pcm, time.monotonic())
        self.assertEqual(meter.total_samples, 128)
        self.assertEqual(meter.clipped_samples, 1)
        self.assertEqual(meter.clipped_frames, 1)

    def test_one_read_measurement_always_stops_and_closes_the_stream(self):
        audio = self.FakeAudio(self._pcm())
        result = audio_test._read_measurement(
            SimpleNamespace(paInt16=8), audio, audio.info, 8,
            "USB test mic", 16000, 1, 0.02, "requested16k",
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "requested16k")
        self.assertEqual(result["peak"], 32700)
        # frames are now PCM buffers, not samples (recorder-compatible).
        self.assertGreaterEqual(result["frames"], 1)
        self.assertEqual(result["total_samples"], result["frames"] * 4)
        self.assertEqual(result["clipped_frames"], result["frames"])
        self.assertEqual(result["clipped_samples"], result["frames"])
        self.assertGreater(result["elapsed_seconds"], 0)
        self.assertGreater(result["expected_frames"], 0)
        self.assertTrue(audio.streams[0].stopped)
        self.assertTrue(audio.streams[0].closed)

    def test_main_prints_one_json_line_and_falls_back_to_native_once(self):
        audio = self.FakeAudio(self._pcm(), native_only=True)
        fake_module = SimpleNamespace(paInt16=8, PyAudio=lambda: audio)
        with mock.patch.dict(sys.modules, {"pyaudio": fake_module}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = audio_test.main(["--index", "8", "--seconds", "0.02"])

        self.assertEqual(code, 0)
        body = out.getvalue()
        self.assertEqual(body.count("\n"), 1)
        payload = json.loads(body.strip())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "native")
        self.assertEqual(payload["opened"], {
            "format": "int16", "rate": 48000, "channels": 2,
        })
        self.assertEqual(payload["requested"], {
            "format": "int16", "rate": 16000, "channels": 1,
        })
        self.assertTrue(payload["fallback_reason"])
        self.assertEqual(payload["native"]["mode"], "native")
        self.assertIsNone(payload["native"]["native"])
        self.assertEqual(len(audio.open_calls), 2)
        self.assertTrue(all(stream.stopped and stream.closed
                            for stream in audio.streams))
        self.assertTrue(audio.terminated)


class VoiceTestDeviceRouteTest(unittest.TestCase):
    """POST /api/voice/test-device: mocked process, mocked locks, no audio."""

    SATURATED = (
        "Saturated: the signal is at or near full scale. Lower the Windows "
        "input volume/boost or try another entry for this microphone."
    )
    SILENT = "Nearly silent: the mic may be muted, too quiet, or this is the wrong entry."

    @staticmethod
    def _prepare_home(root: Path) -> None:
        python_dir = root / "env" / "whisper" / "python"
        python_dir.mkdir(parents=True)
        (python_dir / "python.exe").write_text("stub", encoding="utf-8")
        src_dir = root / "src"
        src_dir.mkdir()
        (src_dir / "test_audio_device.py").write_text("stub", encoding="utf-8")

    @staticmethod
    def _completed(result: dict, *, returncode: int = 0) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=[], returncode=returncode,
            stdout=json.dumps(result), stderr="",
        )

    @staticmethod
    def _result(**overrides) -> dict:
        result = {
            "ok": True,
            "index": 8,
            "device": "USB test mic",
            "requested": {"format": "int16", "rate": 16000, "channels": 1},
            "opened": {"format": "int16", "rate": 16000, "channels": 1},
            "mode": "requested16k",
            "fallback_reason": "",
            "seconds": 3.0,
            "frames": 47,
            "total_samples": 47 * 1024,
            "peak": 1200,
            "rms": 500,
            "dc_offset": -3,
            "clipped_frames": 0,
            "clipped_samples": 0,
            "elapsed_seconds": 3.0,
            "expected_frames": 46.88,
            "peaks_per_second": [1200, 900, 700],
            "error": "",
            "native": None,
        }
        result.update(overrides)
        return result

    def _post(self, body, *, completed=None, run_side_effect=None,
              active=False, capturing=False, speaking=False, cross=True,
              token="token", mic_busy=False, acquire_error=None,
              reserve_error=None):
        with TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            self._prepare_home(root)
            engine = mock.Mock()
            engine.acquire_cross_process_lock.return_value = cross
            if acquire_error is not None:
                engine.acquire_cross_process_lock.side_effect = acquire_error
            coordinator = mock.Mock()
            coordinator.reserve_mic.return_value = None if mic_busy else token
            if reserve_error is not None:
                coordinator.reserve_mic.side_effect = reserve_error
            speech = mock.Mock()
            speech.is_playing.return_value = speaking
            lock = threading.Lock()
            if mic_busy:
                lock.acquire()
            state = {"capturing": capturing}
            stack.enter_context(mock.patch.object(NeonHandler, "alan", object()))
            stack.enter_context(mock.patch.object(ns, "HOME", root))
            stack.enter_context(mock.patch.object(ns, "audio_engine", engine))
            stack.enter_context(mock.patch.object(ns, "audio_coordinator", coordinator))
            stack.enter_context(mock.patch.object(ns, "speech_output", speech))
            stack.enter_context(mock.patch.object(ns, "_mic_lock", lock))
            stack.enter_context(mock.patch.object(ns, "voice_state", state))
            stack.enter_context(mock.patch.object(ns, "_voice_control", {
                "path": "", "mode": "", "active": active,
            }))
            run = stack.enter_context(mock.patch.object(
                ns.subprocess, "run", return_value=completed,
                side_effect=run_side_effect,
            ))
            handler = _FakeHandler(
                "/api/voice/test-device", json.dumps(body).encode("utf-8")
            )
            NeonHandler.do_POST(handler)
        if mic_busy and lock.locked():
            lock.release()
        return handler, run, engine, coordinator, lock, state

    def test_usable_result_uses_the_whisper_interpreter_and_releases_every_guard(self):
        handler, run, engine, coordinator, lock, state = self._post(
            {"index": 8}, completed=self._completed(self._result())
        )
        self.assertEqual(handler.status, 200)
        payload = handler.body_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["index"], 8)
        self.assertEqual(
            payload["verdict"], "Looks usable (peak 1200, average level 500)."
        )
        argv, kwargs = run.call_args
        self.assertEqual(argv[0][2:], ["--index", "8", "--seconds", "3"])
        self.assertTrue(argv[0][0].endswith("env\\whisper\\python\\python.exe"))
        self.assertTrue(argv[0][1].endswith("src\\test_audio_device.py"))
        self.assertEqual(kwargs["timeout"], ns.VOICE_TEST_DEVICE_TIMEOUT)
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["text"])
        self.assertFalse(state["capturing"])
        self.assertFalse(lock.locked())
        coordinator.release_mic.assert_called_once_with("token")
        engine.release_cross_process_lock.assert_called_once_with()

    def test_saturated_and_silent_verdicts_are_exact(self):
        saturated = self._result(rms=12000, peak=32700, clipped_frames=1)
        handler, _run, _engine, _coordinator, _lock, _state = self._post(
            {"index": 8}, completed=self._completed(saturated)
        )
        self.assertEqual(handler.body_json()["verdict"], self.SATURATED)

        silent = self._result(rms=10, peak=100)
        handler, _run, _engine, _coordinator, _lock, _state = self._post(
            {"index": 8}, completed=self._completed(silent)
        )
        self.assertEqual(handler.body_json()["verdict"], self.SILENT)

    def test_native_only_result_is_never_reported_as_usable(self):
        native = self._result(mode="native", opened={
            "format": "int16", "rate": 48000, "channels": 2,
        }, rms=14000, peak=32700, clipped_frames=10,
            fallback_reason="OSError: 16 kHz mono unavailable")
        native["native"] = dict(native, native=None)
        handler, _run, _engine, _coordinator, _lock, _state = self._post(
            {"index": 8}, completed=self._completed(native)
        )
        payload = handler.body_json()
        self.assertTrue(payload["verdict"].startswith("Not usable for Alan"))
        self.assertNotIn("Looks usable", payload["verdict"])
        self.assertEqual(payload["result"]["native"]["mode"], "native")

    def test_abnormal_stream_timing_is_refused(self):
        fast = self._result(frames=1000, elapsed_seconds=0.2)
        handler, _run, _engine, _coordinator, _lock, _state = self._post(
            {"index": 8}, completed=self._completed(fast)
        )
        payload = handler.body_json()
        self.assertTrue(payload["verdict"].startswith("Stream timing abnormal"))
        self.assertIn("buffers in", payload["verdict"])

    def test_sample_level_clipping_saturates_above_two_percent(self):
        clipped = self._result(
            clipped_samples=int(47 * 1024 * 0.03),
            total_samples=47 * 1024,
        )
        handler, _run, _engine, _coordinator, _lock, _state = self._post(
            {"index": 8}, completed=self._completed(clipped)
        )
        self.assertEqual(handler.body_json()["verdict"], self.SATURATED)

    def test_unavailable_device_error_gets_an_actionable_hint(self):
        failed = self._result(ok=False, error="OSError: device unavailable")
        handler, _run, _engine, _coordinator, _lock, _state = self._post(
            {"index": 8}, completed=self._completed(failed)
        )
        verdict = handler.body_json()["verdict"]
        self.assertIn("device may be unavailable", verdict)
        self.assertIn("try another entry", verdict)

    def test_timeout_resets_capturing_and_releases_every_guard(self):
        handler, run, engine, coordinator, lock, state = self._post(
            {"index": 8},
            run_side_effect=subprocess.TimeoutExpired(
                cmd="test", timeout=ns.VOICE_TEST_DEVICE_TIMEOUT
            ),
        )
        payload = handler.body_json()
        self.assertFalse(payload["ok"])
        self.assertEqual(ns.VOICE_TEST_DEVICE_TIMEOUT, 20.0)
        self.assertIn("timed out after 20 seconds", payload["verdict"])
        run.assert_called_once()
        self.assertFalse(state["capturing"])
        self.assertFalse(lock.locked())
        coordinator.release_mic.assert_called_once_with("token")
        engine.release_cross_process_lock.assert_called_once_with()

    def test_invalid_index_is_refused_without_starting_a_process(self):
        for value in (True, "8", -1, 10001):
            with self.subTest(value=value):
                handler, run, _engine, _coordinator, _lock, _state = self._post(
                    {"index": value}
                )
                self.assertEqual(handler.status, 400)
                self.assertFalse(handler.body_json()["ok"])
                run.assert_not_called()

    def test_listen_speaking_and_mic_guards_refuse_before_a_process_starts(self):
        cases = (
            {"active": True},
            {"capturing": True},
            {"speaking": True},
            {"mic_busy": True},
            {"cross": False},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                handler, run, _engine, _coordinator, _lock, _state = self._post(
                    {"index": 8}, **kwargs
                )
                self.assertEqual(handler.status, 409)
                self.assertFalse(handler.body_json()["ok"])
                run.assert_not_called()

    def test_broken_ownership_helpers_fail_closed_without_a_process(self):
        for kwargs in (
            {"acquire_error": RuntimeError("engine broken")},
            {"reserve_error": RuntimeError("coordinator broken")},
        ):
            with self.subTest(kwargs=kwargs):
                handler, run, _engine, _coordinator, _lock, _state = self._post(
                    {"index": 8}, completed=self._completed(self._result()),
                    **kwargs
                )
                self.assertEqual(handler.status, 409)
                self.assertFalse(handler.body_json()["ok"])
                run.assert_not_called()


class VoiceUseDeviceRouteTest(unittest.TestCase):
    """Runtime-only settings.toml writer: one line, one timestamped backup."""

    ORIGINAL_LINES = [
        "# generated by Alan\n",
        "[voice]\n",
        "enabled = true\n",
        "device = 8 # keep this comment\n",
        "threshold = 500\n",
        "\n",
        "[other]\n",
        "value = 1\n",
    ]

    def test_helper_changes_only_the_device_line_and_keeps_a_backup(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.toml"
            original = "".join(self.ORIGINAL_LINES).encode("utf-8")
            path.write_bytes(original)
            with mock.patch.object(ns, "SETTINGS_FILE", path):
                payload = ns._voice_use_device_payload(18)

            self.assertTrue(payload["ok"])
            self.assertEqual(payload["device"], 18)
            self.assertEqual(payload["previous_device"], 8)
            self.assertIn("Device now 18. The next recording uses it.", payload["message"])
            self.assertIn("re-read", payload["message"])
            backup = Path(payload["backup"])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_bytes(), original)
            updated = path.read_text(encoding="utf-8").splitlines(keepends=True)
            self.assertEqual(len(updated), len(self.ORIGINAL_LINES))
            changed = [i for i, line in enumerate(updated)
                       if line != self.ORIGINAL_LINES[i]]
            self.assertEqual(changed, [3])
            self.assertEqual(updated[3], "device = 18 # keep this comment\n")

    def test_windows_crlf_settings_file_is_not_reported_as_a_mismatch(self):
        crlf = "".join(self.ORIGINAL_LINES).replace("\n", "\r\n").encode("utf-8")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.toml"
            path.write_bytes(crlf)
            with mock.patch.object(ns, "SETTINGS_FILE", path):
                payload = ns._voice_use_device_payload(18)
            self.assertTrue(payload["ok"], payload)
            updated = path.read_bytes()
            self.assertEqual(updated.count(b"\r\n"), len(self.ORIGINAL_LINES))
            self.assertIn(b"device = 18 # keep this comment\r\n", updated)
            self.assertNotIn(b"device = 8 #", updated)

    def test_ambiguous_device_key_is_refused_without_writing(self):
        lines = list(self.ORIGINAL_LINES)
        lines.insert(4, "device = 9\n")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.toml"
            original = "".join(lines).encode("utf-8")
            path.write_bytes(original)
            with mock.patch.object(ns, "SETTINGS_FILE", path):
                payload = ns._voice_use_device_payload(18)
            self.assertFalse(payload["ok"])
            self.assertIn("unambiguous", payload["error"])
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(Path(tmp).glob("settings.toml.bak-*")), [])

    @staticmethod
    def _qualifying(index, name):
        return {
            index: {
                "at": time.monotonic(),
                "ok": True,
                "qualifies": True,
                "device": name,
                "verdict": "Looks usable (peak 1, average level 1).",
            }
        }

    def _post(self, body, *, listed, settings_path, tests=None):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(NeonHandler, "alan", object()))
            stack.enter_context(mock.patch.object(ns, "SETTINGS_FILE", settings_path))
            stack.enter_context(mock.patch.object(ns, "_voice_listed_devices", listed))
            stack.enter_context(mock.patch.object(
                ns, "_voice_last_tests", dict(tests or {})
            ))
            stack.enter_context(mock.patch.object(
                ns, "voice_state", {"capturing": False}
            ))
            stack.enter_context(mock.patch.object(ns, "_voice_control", {
                "path": "", "mode": "", "active": False,
            }))
            handler = _FakeHandler(
                "/api/voice/use-device", json.dumps(body).encode("utf-8")
            )
            NeonHandler.do_POST(handler)
        return handler

    def test_route_accepts_only_a_listed_input_index(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.toml"
            path.write_text("".join(self.ORIGINAL_LINES), encoding="utf-8")
            listed = [
                {"index": 0, "name": "speakers", "maxInputChannels": 0},
                {"index": 8, "name": "USB mic", "maxInputChannels": 1},
            ]
            tests = self._qualifying(8, "USB mic")
            handler = self._post(
                {"index": 8}, listed=listed, settings_path=path, tests=tests
            )
            self.assertEqual(handler.status, 200)
            payload = handler.body_json()
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["device"], 8)
            self.assertIn("device = 8", path.read_text(encoding="utf-8"))
            self.assertTrue(list(Path(tmp).glob("settings.toml.bak-*")))

            handler = self._post(
                {"index": 0}, listed=listed, settings_path=path, tests=tests
            )
            self.assertEqual(handler.status, 400)
            self.assertIn("INPUT", handler.body_json()["error"])

    def test_use_requires_a_fresh_qualifying_test(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.toml"
            path.write_text("".join(self.ORIGINAL_LINES), encoding="utf-8")
            listed = [{"index": 8, "name": "USB mic", "maxInputChannels": 1}]
            original = path.read_bytes()

            handler = self._post({"index": 8}, listed=listed, settings_path=path)
            self.assertEqual(handler.status, 409)
            self.assertIn("Press Test", handler.body_json()["error"])
            self.assertEqual(path.read_bytes(), original)

            stale = {8: {"at": time.monotonic() - 901, "qualifies": True,
                         "device": "USB mic", "verdict": "Looks usable"}}
            handler = self._post(
                {"index": 8}, listed=listed, settings_path=path, tests=stale
            )
            self.assertEqual(handler.status, 409)
            self.assertIn("too old", handler.body_json()["error"])
            self.assertEqual(path.read_bytes(), original)

            failed = {8: {"at": time.monotonic(), "qualifies": False,
                          "device": "USB mic", "verdict": "Nearly silent"}}
            handler = self._post(
                {"index": 8}, listed=listed, settings_path=path, tests=failed
            )
            self.assertEqual(handler.status, 409)
            self.assertIn("did not pass", handler.body_json()["error"])
            self.assertEqual(path.read_bytes(), original)

    def test_stale_device_name_warning_only_on_clean_success(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.toml"
            path.write_text("".join(self.ORIGINAL_LINES), encoding="utf-8")
            listed = [{"index": 8, "name": "New USB mic", "maxInputChannels": 1}]
            tests = self._qualifying(8, "Old USB mic")
            handler = self._post(
                {"index": 8}, listed=listed, settings_path=path, tests=tests
            )
            payload = handler.body_json()
            self.assertEqual(handler.status, 200)
            self.assertTrue(payload["ok"])
            self.assertIn("Warning: index 8 tested as", payload["message"])
            self.assertIn("Press Test again", payload["stale_device_warning"])


class InlineScriptSyntaxTest(unittest.TestCase):
    """Catch JavaScript syntax errors before shipping the desktop UI."""

    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = (ROOT / "src" / "alan" / "desktop" / "resources"
                / "neon" / "index.html").read_text(encoding="utf-8")
        blocks = re.findall(
            r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html, re.IGNORECASE
        )
        self.assertTrue(blocks, "index.html has no inline script to check")
        for number, script in enumerate(blocks):
            if not script.strip():
                continue
            with self.subTest(block=number), TemporaryDirectory() as tmp:
                path = Path(tmp) / f"inline-{number}.js"
                path.write_text(script, encoding="utf-8")
                checked = subprocess.run(
                    [node, "--check", str(path)],
                    capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(
                    checked.returncode, 0,
                    f"inline script {number}: {checked.stderr.strip()[:800]}",
                )


if __name__ == "__main__":
    unittest.main()
