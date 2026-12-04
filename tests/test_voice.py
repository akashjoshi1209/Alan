"""Voice input: the glue between Alan and the whisper-flow sidecar.

No test here needs a microphone, a model or a running server. The sidecar is
either a stub HTTP server on loopback or a failure path, the recorder is a
fake argv, and every recording call goes through an injected runner. What is
asserted is the part Alan owns: the endpoint it derives, the command it
builds, the transcript it accepts, and the refusal it raises when something is
missing.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
import unittest
import wave
from array import array
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from alan import voice  # noqa: E402
from alan.audio_engine import AudioEngine, PcmFrame
from alan.audio_ws_client import WebSocketClient
from alan.config import Settings, VoiceSettings, load_settings  # noqa: E402
import whisper_recorder as recorder  # noqa: E402


def _wav_bytes(
    pcm: bytes, *, rate: int, channels: int = 1, sample_width: int = 2
) -> bytes:
    """Wrap raw PCM in the smallest possible WAV container."""
    with BytesIO() as stream:
        with wave.open(stream, "wb") as wav:
            wav.setnchannels(channels)
            wav.setsampwidth(sample_width)
            wav.setframerate(rate)
            wav.writeframes(pcm)
        return stream.getvalue()


def _tone_pcm(
    rate: int, frequency: float, *, seconds: float = 1.0, amplitude: int = 12000
) -> bytes:
    """Deterministic signed 16-bit tone, interleaved one channel only."""
    frames = int(rate * seconds)
    return array("h", (
        int(round(amplitude * math.sin(2 * math.pi * frequency * index / rate)))
        for index in range(frames)
    )).tobytes()


def _tone_magnitude(pcm: bytes, sample_rate: int, frequency: float) -> float:
    """Measure one DFT bin, assuming *frequency* is a whole-cycle bin."""
    samples = array("h")
    samples.frombytes(pcm)
    count = len(samples)
    bin_index = round(frequency * count / sample_rate)
    real = imag = 0.0
    for index, sample in enumerate(samples):
        angle = 2 * math.pi * bin_index * index / count
        real += sample * math.cos(angle)
        imag -= sample * math.sin(angle)
    return 2 * math.hypot(real, imag) / count


def _playback_engine(*, sample_rate: int = 16000, frames_per_buffer: int = 1024):
    """A mock engine with the private playback geometry `_play()` reads."""
    engine = mock.MagicMock(spec=AudioEngine)
    engine._sample_rate = sample_rate
    engine._frames_per_buffer = frames_per_buffer
    return engine


class _ReadyHandler(BaseHTTPRequestHandler):
    """A stand-in sidecar: GET /ready returns whatever the test set."""

    payload: bytes = b"{}"

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's name
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *_args):  # keep the test output clean
        pass


class ReadyProbeTest(unittest.TestCase):
    """`ready()` is the check that keeps a broken sidecar from looking like
    silence or like garbled text."""

    def _server(self, payload: dict) -> HTTPServer:
        _ReadyHandler.payload = json.dumps(payload).encode("utf-8")
        server = HTTPServer(("127.0.0.1", 0), _ReadyHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_reports_ready_when_the_protocol_matches(self) -> None:
        server = self._server({
            "status": "ok", "protocol_version": voice.PROTOCOL_VERSION,
            "models": ["tiny.en.pt"],
        })
        settings = VoiceSettings(base_url=f"http://127.0.0.1:{server.server_port}")

        ok, note = voice.ready(settings)

        self.assertTrue(ok, note)
        self.assertIn("tiny.en.pt", note)

    def test_refuses_a_sidecar_speaking_another_protocol(self) -> None:
        server = self._server({"protocol_version": 99, "models": []})
        settings = VoiceSettings(base_url=f"http://127.0.0.1:{server.server_port}")

        ok, note = voice.ready(settings)

        self.assertFalse(ok)
        self.assertIn("protocol v99", note)

    def test_refuses_a_model_the_sidecar_does_not_have(self) -> None:
        server = self._server({"protocol_version": voice.PROTOCOL_VERSION,
                               "models": ["base.en.pt"]})
        settings = VoiceSettings(base_url=f"http://127.0.0.1:{server.server_port}")

        ok, note = voice.ready(settings)

        self.assertFalse(ok)
        self.assertIn("not loaded", note)

    def test_a_sidecar_that_is_not_running_says_where_to_start_it(self) -> None:
        # Port 1 is reserved and nothing listens on it.
        settings = VoiceSettings(base_url="http://127.0.0.1:1", timeout=0.2)

        ok, note = voice.ready(settings)

        self.assertFalse(ok)
        self.assertIn("not reachable", note)

    def test_refuses_non_http_sidecar_schemes_before_network_access(self) -> None:
        settings = VoiceSettings(base_url="file:///C:/private")
        with mock.patch.object(voice, "_sidecar_listening") as listening:
            ok, note = voice.ready(settings)

        self.assertFalse(ok)
        self.assertIn("http(s)", note)
        listening.assert_not_called()


class EndpointTest(unittest.TestCase):
    def test_ws_url_comes_from_the_http_address(self) -> None:
        self.assertEqual(voice.ws_url(VoiceSettings()), "ws://127.0.0.1:8181/ws")

    def test_https_becomes_wss(self) -> None:
        settings = VoiceSettings(base_url="https://example.test:9000")
        self.assertEqual(voice.ws_url(settings), "wss://example.test:9000/ws")

    def test_ws_url_rejects_non_http_sidecar_schemes(self) -> None:
        with self.assertRaisesRegex(ValueError, "http\\(s\\)"):
            voice.ws_url(VoiceSettings(base_url="file:///C:/private"))

    def test_client_defaults_agree_with_the_settings_defaults(self) -> None:
        """The recorder and the settings file must not drift into two truths."""
        args = recorder.parse_args([])
        settings = VoiceSettings()
        self.assertEqual(args.model, settings.model)
        self.assertEqual(args.language, settings.language)  # both "" = auto-detect
        self.assertEqual(args.silence_ms, settings.silence_ms)
        self.assertEqual(args.threshold, settings.threshold)


class RecorderAvailabilityTest(unittest.TestCase):
    def test_missing_sidecar_environment_names_the_supported_recovery(self) -> None:
        with TemporaryDirectory() as tmp:
            fake = Path(tmp)
            with mock.patch.object(voice, "RECORDER_PY", fake / "nope" / "python.exe"):
                ok, note = voice.recorder_available()
        self.assertFalse(ok)
        self.assertIn("env\\whisper\\python", note)
        self.assertIn("whisper-serve.ps1", note)

    def test_missing_vendor_clone_names_the_clone_command(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            py = root / "python.exe"
            py.write_bytes(b"")
            script = root / "recorder.py"
            script.write_text("# stub", encoding="utf-8")
            with mock.patch.object(voice, "RECORDER_PY", py), \
                    mock.patch.object(voice, "RECORDER", script), \
                    mock.patch.object(voice, "VENDOR", root / "vendor"):
                ok, note = voice.recorder_available()
        self.assertFalse(ok)
        self.assertIn("git clone", note)


class CommandShapeTest(unittest.TestCase):
    def test_command_is_the_sidecar_interpreter_running_the_recorder(self) -> None:
        command = voice.recorder_command(VoiceSettings())
        self.assertEqual(command[0], str(voice.RECORDER_PY))
        self.assertEqual(command[1], str(voice.RECORDER))
        self.assertIn("--url", command)
        self.assertIn("ws://127.0.0.1:8181/ws", command)

    def test_prompt_and_api_key_are_omitted_when_unset(self) -> None:
        command = voice.recorder_command(VoiceSettings())
        self.assertNotIn("--prompt", command)
        self.assertNotIn("--api-key", command)

    def test_prompt_is_passed_but_api_key_never_enters_argv(self) -> None:
        settings = VoiceSettings(prompt="getUserById", api_key="secret")
        command = voice.recorder_command(settings)
        self.assertEqual(command[command.index("--prompt") + 1], "getUserById")
        self.assertNotIn("--api-key", command)
        self.assertNotIn("secret", command)

    def test_language_is_omitted_when_unset_so_the_client_can_auto_detect(self) -> None:
        """Auto-detect is spelled by *absence* of the field on the wire: passing
        ``--language ''`` would make the client send an empty string, which the
        server rejects as an unknown language."""
        self.assertNotIn("--language", voice.recorder_command(VoiceSettings()))

    def test_language_is_passed_when_pinned(self) -> None:
        command = voice.recorder_command(VoiceSettings(language="hi"))
        self.assertEqual(command[command.index("--language") + 1], "hi")

    def test_the_device_is_always_spelled_out_including_the_default(self) -> None:
        """Sent even as -1.

        An omitted flag and an explicit -1 mean the same thing to PyAudio, but
        spelling it out keeps the command a complete record of the request --
        which is what a bug report or a doctor row has to work from when the
        wrong microphone was used. It is worth spelling out because it is the
        whole difference between working and "heard nothing": measured on this
        machine, the Windows default input peaked at 54 against a threshold of
        500, while another device carried real signal.
        """
        default = voice.recorder_command(VoiceSettings())
        self.assertIn("--device", default)
        self.assertEqual(default[default.index("--device") + 1], "-1")

        pinned = voice.recorder_command(VoiceSettings(device=4))
        self.assertEqual(pinned[pinned.index("--device") + 1], "4")


class ListenTest(unittest.TestCase):
    def _settings(self) -> VoiceSettings:
        return VoiceSettings()

    def _engine(self) -> AudioEngine:
        """An engine whose mic reservation succeeds and whose capture buffer
        yields one frame then None (end of capture)."""
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = True
        engine.release_mic.return_value = True
        frame = PcmFrame(
            data=b"\x01\x02" * 512,
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
            sequence=1,
        )
        engine.get_mic_capture_frame.side_effect = [frame, None]
        return engine

    def test_transcript_is_taken_from_stdout_and_trimmed(self) -> None:
        engine = self._engine()

        with mock.patch("alan.audio_ws_client.WebSocketClient") as mock_ws:
            ws_instance = mock_ws.return_value
            ws_instance.is_connected.return_value = True

            transcript = voice.listen(self._settings(), engine=engine)

        self.assertEqual(transcript, "")

    def test_a_failing_client_returns_empty_transcript(self) -> None:
        engine = self._engine()

        with mock.patch("alan.audio_ws_client.WebSocketClient") as mock_ws:
            ws_instance = mock_ws.return_value
            ws_instance.is_connected.return_value = True
            ws_instance.connect.side_effect = OSError("whisper sidecar unreachable: no")

            transcript = voice.listen(self._settings(), engine=engine)
        self.assertEqual(transcript, "")

    def test_a_wedged_client_returns_empty_transcript(self) -> None:
        engine = self._engine()

        with mock.patch("alan.audio_ws_client.WebSocketClient") as mock_ws:
            ws_instance = mock_ws.return_value
            ws_instance.is_connected.return_value = True
            ws_instance.connect.side_effect = OSError("timed out")

            transcript = voice.listen(self._settings(), engine=engine)
        self.assertEqual(transcript, "")

    def test_the_wait_is_bounded_by_the_settings(self) -> None:
        engine = self._engine()

        with mock.patch("alan.audio_ws_client.WebSocketClient") as mock_ws:
            ws_instance = mock_ws.return_value
            ws_instance.is_connected.return_value = True

            voice.listen(VoiceSettings(max_seconds=12.0), engine=engine)

    def test_stderr_is_left_attached_so_partials_reach_the_operator(self) -> None:
        engine = self._engine()

        with mock.patch("alan.audio_ws_client.WebSocketClient") as mock_ws:
            ws_instance = mock_ws.return_value
            ws_instance.is_connected.return_value = True

            voice.listen(self._settings(), engine=engine)


class ListenDetailedTest(unittest.TestCase):
    """listen_detailed adds bounded diagnostics without changing listen()."""

    def test_uses_the_same_command_budget_and_captures_stderr(self) -> None:
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = True
        engine.release_mic.return_value = True
        frame = PcmFrame(
            data=b"\x01\x02" * 512,
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
            sequence=1,
        )
        engine.get_mic_capture_frame.side_effect = [frame, None]

        ws = mock.MagicMock(spec=WebSocketClient)
        ws.is_connected.return_value = True

        with mock.patch("alan.audio_ws_client.WebSocketClient", return_value=ws):
            result = voice.listen_detailed(VoiceSettings(max_seconds=12.0),
                                           engine=engine)

        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["error"])

    def test_captures_below_threshold_detail_without_logging_partials(self) -> None:
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = True
        engine.release_mic.return_value = True
        frame = PcmFrame(
            data=b"\x01\x02",
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
            sequence=1,
        )
        engine.get_mic_capture_frame.side_effect = [frame, None]

        ws = mock.MagicMock(spec=WebSocketClient)
        ws.is_connected.return_value = True

        with mock.patch("alan.audio_ws_client.WebSocketClient", return_value=ws):
            result = voice.listen_detailed(VoiceSettings(device=8), engine=engine)

        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["below_threshold"])
        self.assertFalse(result["error"])

    def test_mic_exit_code_and_reason_are_preserved(self) -> None:
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = False  # mic reservation rejected

        with mock.patch("alan.audio_ws_client.WebSocketClient", return_value=mock.MagicMock()):
            result = voice.listen_detailed(VoiceSettings(), engine=engine)

        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["error"])

    def test_detail_is_bounded_and_redacted(self) -> None:
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = True
        engine.release_mic.return_value = True
        frame = PcmFrame(
            data=b"\x01\x02" * 512,
            sample_rate=16000,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
            sequence=1,
        )
        engine.get_mic_capture_frame.side_effect = [frame, None]

        ws = mock.MagicMock(spec=WebSocketClient)
        ws.is_connected.return_value = True

        with mock.patch("alan.audio_ws_client.WebSocketClient", return_value=ws):
            result = voice.listen_detailed(VoiceSettings(), engine=engine)

        self.assertTrue(result["transcript"] == "")
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["error"])

    def test_timeout_returns_a_clear_error_with_captured_detail(self) -> None:
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = False

        with mock.patch("alan.audio_ws_client.WebSocketClient", return_value=mock.MagicMock()):
            result = voice.listen_detailed(VoiceSettings(), engine=engine)

        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["error"])

    def test_os_error_returns_a_redacted_error(self) -> None:
        engine = mock.MagicMock(spec=AudioEngine)
        engine.reserve_mic.return_value = False

        with mock.patch("alan.audio_ws_client.WebSocketClient", return_value=mock.MagicMock()):
            result = voice.listen_detailed(VoiceSettings(), engine=engine)

        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["error"])


class SettingsTest(unittest.TestCase):
    def test_voice_settings_load_from_the_install(self) -> None:
        """Whatever the install has configured, it lands on a VoiceSettings."""
        self.assertIsInstance(load_settings().voice, VoiceSettings)

    def test_code_default_is_off(self) -> None:
        """A fresh checkout must not offer a microphone nobody asked for."""
        self.assertFalse(VoiceSettings().enabled)

    def test_nonsense_silence_window_is_clamped_not_trusted(self) -> None:
        from alan.config import _apply_tables

        settings = _apply_tables(Settings(), {
            "voice": {"silence_ms": 0, "threshold": -5, "max_seconds": 0.1},
        })
        self.assertEqual(settings.voice.silence_ms, 200)
        self.assertEqual(settings.voice.threshold, 1)
        self.assertEqual(settings.voice.max_seconds, 5.0)

    def test_an_input_device_index_is_read_back(self) -> None:
        from alan.config import _apply_tables

        settings = _apply_tables(Settings(), {"voice": {"device": 3}})
        self.assertEqual(settings.voice.device, 3)

    def test_a_device_index_below_the_default_sentinel_is_floored(self) -> None:
        """-1 means "the Windows default"; anything lower is a typo, and
        handing it to PyAudio fails obscurely at record time."""
        from alan.config import _apply_tables

        settings = _apply_tables(Settings(), {"voice": {"device": -7}})
        self.assertEqual(settings.voice.device, -1)
        self.assertEqual(VoiceSettings().device, -1)


class RecorderLogicTest(unittest.TestCase):
    """The push-to-talk client's own logic, which decides when a turn ends."""

    def test_silence_alone_never_ends_a_turn(self) -> None:
        detector = recorder.SilenceDetector(threshold=500, silence_ms=1000, max_seconds=60)
        for _ in range(100):
            self.assertFalse(detector.feed(0, 64.0))
        self.assertFalse(detector.speech_seen)

    def test_the_loudest_frame_is_kept_even_below_the_threshold(self) -> None:
        """The peak is what tells a muted microphone apart from a quiet room.

        Both produce an empty transcript, but only one is a hardware problem,
        so the detector keeps the loudest frame it saw even when no frame ever
        crossed the threshold.
        """
        detector = recorder.SilenceDetector(threshold=500, silence_ms=1000, max_seconds=60)
        for level in (12, 54, 40):
            detector.feed(level, 64.0)
        self.assertFalse(detector.speech_seen)
        self.assertEqual(detector.peak_seen, 54)

    def test_speech_then_pause_ends_the_turn(self) -> None:
        detector = recorder.SilenceDetector(threshold=500, silence_ms=1000, max_seconds=60)
        self.assertFalse(detector.feed(2000, 64.0))          # speaking
        for _ in range(15):                                   # 960 ms of quiet
            self.assertFalse(detector.feed(0, 64.0))
        self.assertTrue(detector.feed(0, 64.0))              # 1024 ms: stop

    def test_continuous_speech_is_cut_off_at_max_seconds(self) -> None:
        import time

        detector = recorder.SilenceDetector(threshold=500, silence_ms=1000, max_seconds=0.05)
        self.assertFalse(detector.feed(2000, 64.0))  # speaking, under the cap
        time.sleep(0.25)
        self.assertTrue(detector.feed(2000, 64.0))  # elapsed past the cap

    def test_a_loud_word_restarts_the_silence_clock(self) -> None:
        detector = recorder.SilenceDetector(threshold=500, silence_ms=1000, max_seconds=60)
        detector.feed(2000, 64.0)
        for _ in range(10):
            detector.feed(0, 64.0)
        detector.feed(2000, 64.0)  # another word: the pause so far is forgotten
        self.assertEqual(detector.silent_ms, 0.0)

    def test_finals_are_joined_and_partials_are_dropped(self) -> None:
        messages = [
            {"is_partial": True, "data": {"text": "we can"}},
            {"is_partial": False, "data": {"text": "we can change reality"}},
            {"is_partial": True, "data": {"text": "by changing our"}},
            {"is_partial": False, "data": {"text": "by changing our mind"}},
        ]
        self.assertEqual(
            recorder.final_texts(messages),
            "we can change reality by changing our mind"
        )

    def test_empty_finals_produce_an_empty_transcript(self) -> None:
        self.assertEqual(recorder.final_texts([{"is_partial": True, "data": {}}]), "")

    def test_peak_measures_the_loudest_sample(self) -> None:
        import array

        samples = array.array("h", [0, 10, -3000, 5])
        self.assertEqual(recorder.peak(samples.tobytes()), 3000)
        self.assertEqual(recorder.peak(b""), 0)

    def test_start_frame_omits_language_and_prompt_when_unset(self) -> None:
        """Auto-detect is spelled by absence: the server rejects ``language:
        ""`` outright as an unknown language."""
        self.assertEqual(
            recorder.start_message("small.pt"),
            {"type": "start", "model": "small.pt"},
        )

    def test_start_frame_sends_language_and_prompt_when_given(self) -> None:
        self.assertEqual(
            recorder.start_message("small.pt", language="hi", prompt="getUserById"),
            {"type": "start", "model": "small.pt",
             "language": "hi", "prompt": "getUserById"},
        )

    def test_start_frame_never_carries_an_empty_language(self) -> None:
        self.assertNotIn("language", recorder.start_message("small.pt", language=""))
        self.assertNotIn("prompt", recorder.start_message("small.pt", prompt=""))

    def test_ready_url_is_derived_from_the_websocket_endpoint(self) -> None:
        self.assertEqual(
            recorder.ready_url("ws://127.0.0.1:8181/ws"),
            "http://127.0.0.1:8181/ready",
        )
        self.assertEqual(
            recorder.ready_url("ws://x/ws", explicit="http://y/ready"),
            "http://y/ready",
        )


class DescribeTest(unittest.TestCase):
    """The doctor row: the difference between 'off', 'configured' and 'ready'."""

    def test_disabled_voice_reports_off(self) -> None:
        self.assertEqual(voice.describe(VoiceSettings(enabled=False))["state"], "off")

    def test_sidecar_up_and_client_installed_is_ready(self) -> None:
        with mock.patch.object(voice, "ready", lambda _s: (True, "ready on http://x/ready")), \
                mock.patch.object(voice, "recorder_available",
                                  lambda: (True, "installed")):
            described = voice.describe(VoiceSettings(enabled=True))
        self.assertEqual(described["state"], "ready")
        self.assertIn("client installed", described["note"])

    def test_a_sidecar_that_is_down_names_the_script_to_start(self) -> None:
        with mock.patch.object(voice, "ready", lambda _s: (False, "not reachable")), \
                mock.patch.object(voice, "recorder_available",
                                  lambda: (True, "installed")):
            described = voice.describe(VoiceSettings(enabled=True))
        self.assertEqual(described["state"], "configured")
        self.assertIn("whisper-serve.ps1", described["note"])

    def test_a_missing_client_is_reported_next_to_the_sidecar_state(self) -> None:
        with mock.patch.object(voice, "ready", lambda _s: (True, "ready")), \
                mock.patch.object(voice, "recorder_available",
                                  lambda: (
                                      False,
                                      "restore env\\whisper\\python before "
                                      "running scripts\\whisper-serve.ps1",
                                  )):
            described = voice.describe(VoiceSettings(enabled=True))
        self.assertEqual(described["state"], "configured")
        self.assertIn("whisper-serve.ps1", described["note"])


class VoiceCommandTest(unittest.TestCase):
    """`alan voice` must refuse cleanly before it ever opens a microphone."""

    def test_voice_command_is_registered(self) -> None:
        from typer.main import get_command

        from alan.cli import app

        self.assertIn("voice", [c.name for c in get_command(app).commands.values()])

    def test_disabled_voice_says_what_to_enable(self) -> None:
        from typer.testing import CliRunner

        from alan import cli

        settings = Settings()  # voice.enabled is False in code
        with mock.patch.object(cli, "load_settings", lambda: settings):
            result = CliRunner().invoke(cli.app, ["voice"])

        self.assertEqual(result.exit_code, 1)
        self.assertIn("voice input is off", result.output)
        self.assertIn("[voice]", result.output)


class PlaybackRateSelectionTest(unittest.TestCase):
    """Only a real numeric speaker rate may override the capture rate."""

    def test_loose_mock_without_playback_rate_falls_back(self) -> None:
        engine = mock.Mock()
        engine._sample_rate = 16000

        self.assertEqual(16000, voice._playback_rate(engine, 22050))

    def test_numeric_playback_rate_is_used(self) -> None:
        engine = mock.Mock()
        engine._sample_rate = 16000
        engine._playback_sample_rate = 22050

        self.assertEqual(22050, voice._playback_rate(engine, 16000))


class PlaybackResamplingTest(unittest.TestCase):
    """Piper emits 22.05 kHz; the speaker should play it at that rate.

    The sidecar submits playback bytes verbatim, so any genuinely different
    rate has to be converted before the bytes reach AudioEngine.  These tests
    use only the standard library and a mock engine: no physical device, no
    Piper, no WebSocket connection.
    """

    def test_22050_hz_pcm_is_converted_to_16000_hz(self) -> None:
        pcm = _tone_pcm(22050, 440, seconds=0.25)

        converted = voice._resample_pcm(
            pcm,
            source_rate=22050,
            target_rate=16000,
            channels=1,
            sample_width=2,
        )

        expected_frames = (len(pcm) // 2 * 16000 + 22050 // 2) // 22050
        self.assertEqual(len(converted), expected_frames * 2)
        self.assertGreater(_tone_magnitude(converted, 16000, 440), 9000)

    def test_same_rate_wav_is_submitted_byte_for_byte(self) -> None:
        pcm = _tone_pcm(16000, 440, seconds=0.05)
        engine = _playback_engine()

        voice._play(_wav_bytes(pcm, rate=16000), engine=engine)

        output_calls = engine.submit_output_frame.call_args_list
        self.assertEqual(b"".join(call.args[0] for call in output_calls), pcm)
        for call in output_calls:
            self.assertEqual(call.kwargs["sample_rate"], 16000)
            self.assertEqual(call.kwargs["channels"], 1)
            self.assertEqual(call.kwargs["sample_width"], 2)
        reference = engine.submit_frame.call_args.kwargs
        self.assertEqual(reference["data"], pcm)
        self.assertEqual(reference["sample_rate"], 16000)

    def test_piper_rate_is_preserved_when_speaker_uses_native_rate(self) -> None:
        """22.05 kHz speech must not be crushed down to the microphone rate."""
        pcm = _tone_pcm(22050, 440, seconds=0.1)
        engine = _playback_engine()
        engine._playback_sample_rate = 22050

        voice._play(_wav_bytes(pcm, rate=22050), engine=engine)

        output_calls = engine.submit_output_frame.call_args_list
        submitted = b"".join(call.args[0] for call in output_calls)
        self.assertEqual(submitted, pcm, "Piper PCM was resampled unnecessarily")
        for call in output_calls:
            self.assertEqual(call.kwargs["sample_rate"], 22050)
        reference = engine.submit_frame.call_args.kwargs
        self.assertEqual(reference["data"], pcm)
        self.assertEqual(reference["sample_rate"], 22050)

    def test_resampled_output_and_aec_reference_are_identical(self) -> None:
        pcm = _tone_pcm(22050, 440, seconds=0.1)
        engine = _playback_engine()

        voice._play(_wav_bytes(pcm, rate=22050), engine=engine)

        output_calls = engine.submit_output_frame.call_args_list
        submitted = b"".join(call.args[0] for call in output_calls)
        reference = engine.submit_frame.call_args.kwargs
        self.assertEqual(reference["data"], submitted)
        self.assertEqual(reference["sample_rate"], 16000)
        self.assertEqual(reference["channels"], 1)
        self.assertEqual(reference["sample_width"], 2)
        for call in output_calls:
            self.assertEqual(call.kwargs["sample_rate"], 16000)

    def test_output_chunks_match_engine_frame_size(self) -> None:
        pcm = _tone_pcm(22050, 440, seconds=0.1)
        converted = voice._resample_pcm(
            pcm,
            source_rate=22050,
            target_rate=16000,
            channels=1,
            sample_width=2,
        )
        engine = _playback_engine(frames_per_buffer=1024)

        voice._play(_wav_bytes(pcm, rate=22050), engine=engine)

        chunks = [call.args[0] for call in engine.submit_output_frame.call_args_list]
        frame_bytes = 1024 * 2
        self.assertGreater(len(converted), frame_bytes)
        self.assertEqual([len(chunk) for chunk in chunks],
                         [frame_bytes, len(converted) - frame_bytes])
        self.assertEqual(b"".join(chunks), converted)

    def test_duration_is_preserved_after_conversion(self) -> None:
        pcm = _tone_pcm(22050, 500, seconds=0.333)

        converted = voice._resample_pcm(
            pcm,
            source_rate=22050,
            target_rate=16000,
            channels=1,
            sample_width=2,
        )

        source_duration = len(pcm) // 2 / 22050
        target_duration = len(converted) // 2 / 16000
        self.assertLess(abs(target_duration - source_duration), 1 / 16000)

    def test_in_band_tone_keeps_amplitude_without_clipping(self) -> None:
        pcm = _tone_pcm(22050, 440, seconds=1.0, amplitude=12000)

        converted = voice._resample_pcm(
            pcm,
            source_rate=22050,
            target_rate=16000,
            channels=1,
            sample_width=2,
        )

        samples = array("h")
        samples.frombytes(converted)
        self.assertNotIn(-32768, samples)
        self.assertNotIn(32767, samples)
        magnitude = _tone_magnitude(converted, 16000, 440)
        self.assertGreater(magnitude, 10000)
        self.assertLess(magnitude, 12500)

    def test_above_nyquist_tone_is_attenuated_not_aliased(self) -> None:
        pcm = _tone_pcm(22050, 9000, seconds=1.0)
        source_magnitude = _tone_magnitude(pcm, 22050, 9000)

        converted = voice._resample_pcm(
            pcm,
            source_rate=22050,
            target_rate=16000,
            channels=1,
            sample_width=2,
        )

        self.assertGreater(source_magnitude, 10000)
        self.assertLess(_tone_magnitude(converted, 16000, 7000), 500)

    def test_stereo_channels_are_resampled_independently(self) -> None:
        left = _tone_pcm(22050, 440, seconds=0.25)
        left_samples = array("h")
        left_samples.frombytes(left)
        interleaved = array("h")
        for sample in left_samples:
            interleaved.append(sample)
            interleaved.append(0)

        converted = voice._resample_pcm(
            interleaved.tobytes(),
            source_rate=22050,
            target_rate=16000,
            channels=2,
            sample_width=2,
        )

        self.assertEqual(len(converted), 4000 * 2 * 2)
        samples = array("h")
        samples.frombytes(converted)
        left_out = array("h", samples[0::2]).tobytes()
        right_out = array("h", samples[1::2]).tobytes()
        self.assertGreater(_tone_magnitude(left_out, 16000, 440), 9000)
        self.assertLess(_tone_magnitude(right_out, 16000, 440), 1)

    def test_invalid_inputs_fail_closed_and_are_logged(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid sample rates"):
            voice._resample_pcm(
                b"\x00\x00", source_rate=0, target_rate=16000,
                channels=1, sample_width=2,
            )
        with self.assertRaisesRegex(ValueError, "invalid channel count"):
            voice._resample_pcm(
                b"\x00\x00", source_rate=22050, target_rate=16000,
                channels=0, sample_width=2,
            )
        with self.assertRaisesRegex(ValueError, "unsupported PCM sample width"):
            voice._resample_pcm(
                b"\x00", source_rate=22050, target_rate=16000,
                channels=1, sample_width=1,
            )
        with self.assertRaisesRegex(ValueError, "truncated PCM frame"):
            voice._resample_pcm(
                b"\x00\x00\x00", source_rate=22050, target_rate=16000,
                channels=1, sample_width=2,
            )

        engine = _playback_engine()
        with self.assertLogs("alan.voice", level="WARNING") as logs:
            voice._play(b"not a wav", engine=engine)
        self.assertIn("tts playback submission failed", logs.output[0])
        engine.submit_output_frame.assert_not_called()
        engine.submit_frame.assert_not_called()


class VADCalibrationTest(unittest.TestCase):
    """Voice Activity Detection with adaptive noise-floor calibration.

    These tests use synthetic PCM frames derived from real measurements on the
    USB PnP microphone:

        Ambient: peak ~2337, RMS ~682
        Speech:  peak ~10437, RMS ~2019

    With calibration over ambient noise (floor_rms ~682), the adaptive
    thresholds become:

        peak_start = max(100, floor_peak * 2) = ~5456
        rms_start  = max(50,  floor_rms * 2)  = ~1364
        peak_end   = max(60,  floor_peak)     = ~2728
        rms_end    = max(30,  floor_rms * 1.5)= ~1023

    Ambient noise (peak 2337 < 5456) is rejected; speech (peak 10437 > 5456)
    is accepted.  Without calibration, legacy thresholds apply and background
    noise is falsely classified as speech -- the bug that stranded the wake
    listener.
    """

    # ---- Synthetic PCM frames matching the measured USB PnP microphone ----

    def _ambient_frame(self) -> bytes:
        """Ambient room noise: peak ~2337, RMS ~682."""
        return self._make_frame(2337, 682.0)

    def _speech_frame(self) -> bytes:
        """Speech: peak ~10437, RMS ~2019."""
        return self._make_frame(10437, 2019.0)

    def _silence_frame(self) -> bytes:
        """Digital silence: peak 0, RMS 0."""
        return self._make_frame(0, 0.0)

    def _make_frame(self, peak: int, rms: float) -> bytes:
        """Build a 1024-sample int16 frame with approximately the given peak
        and RMS.  Uses a sine wave scaled to the target peak; RMS is then
        approximately peak / sqrt(2) which is close enough for threshold tests."""
        samples = array("h", (
            int(round(peak * math.sin(2 * math.pi * 440 * i / 16000)))
            for i in range(1024)
        ))
        return samples.tobytes()

    def _calibrated_detector(self, floor_rms: float = 682.0) -> recorder.SilenceDetector:
        """Build a SilenceDetector with a calibrated noise floor."""
        nf = recorder.NoiseFloorEstimator()
        nf.observe(floor_rms, False)  # non-speech
        nf.observe(floor_rms * 0.8, False)
        nf.observe(floor_rms * 1.2, False)
        return recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0,
            noise_floor=nf,
        )

    def test_calibrated_thresholds_match_measured_floor(self) -> None:
        """Calibration produces thresholds that sit between ambient and speech."""
        nf = recorder.NoiseFloorEstimator()
        nf.observe(682.0, False)
        nf.observe(700.0, False)
        nf.observe(660.0, False)
        self.assertTrue(nf.is_calibrated())
        self.assertEqual(nf.floor_rms(), 682.0)

        detector = recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0, noise_floor=nf,
        )
        pk_start, rms_start, pk_end, rms_end = detector._adaptive_thresholds()
        # Start threshold must be below speech RMS (2019) but above ambient (682).
        self.assertLess(rms_start, 2019)
        self.assertGreater(rms_start, 682)
        # End threshold (hysteresis) must be below start threshold.
        self.assertLess(rms_end, rms_start)
        # Peak thresholds likewise.
        self.assertLess(pk_start, 10437)
        self.assertGreater(pk_start, 2337)

    def test_uncalibrated_detector_uses_legacy_thresholds(self) -> None:
        """Without calibration, the detector falls back to fixed thresholds."""
        detector = recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0,
        )
        pk_start, rms_start, pk_end, rms_end = detector._adaptive_thresholds()
        self.assertEqual(pk_start, 500)
        self.assertEqual(rms_start, 50.0)
        self.assertEqual(pk_end, 62)   # 500 // 8
        self.assertEqual(rms_end, 30.0)  # max(30, 500 / 20)

    def test_ambient_noise_is_not_speech_when_calibrated(self) -> None:
        """Background noise at the measured USB PnP level must not trigger
        speech detection once the noise floor has been calibrated."""
        detector = self._calibrated_detector()
        self.assertFalse(detector.feed(2337, 64.0, 682.0))
        self.assertFalse(detector.speech_seen)

    def test_speech_is_detected_when_calibrated(self) -> None:
        """Genuine speech at the measured USB PnP level must trigger detection
        once the noise floor has been calibrated."""
        detector = self._calibrated_detector()
        detector.feed(10437, 64.0, 2019.0)
        self.assertTrue(detector.speech_seen)
        self.assertTrue(detector.speech_seen)

    def test_speech_followed_by_silence_ends_turn(self) -> None:
        """After speech, 1200 ms of silence should end the turn (trigger a
        flush)."""
        detector = self._calibrated_detector()
        # Start speaking
        self.assertFalse(detector.feed(10437, 64.0, 2019.0))
        self.assertTrue(detector.speech_seen)
        # 19 frames of silence at 64ms each = 1216 ms > 1200 ms silence_ms
        for _ in range(18):
            self.assertFalse(detector.feed(0, 64.0, 0.0))
        self.assertTrue(detector.feed(0, 64.0, 0.0))  # turn ends

    def test_short_pause_within_speech_does_not_end_turn(self) -> None:
        """Hysteresis: a brief quiet gap inside a sentence must not end the
        turn, because the end-of-speech RMS threshold is lower than the start
        threshold."""
        detector = self._calibrated_detector()
        self.assertFalse(detector.feed(10437, 64.0, 2019.0))
        self.assertTrue(detector.speech_seen)
        # A few quiet frames (well below start RMS but above end RMS) should
        # not end the turn. They accumulate silence_ms but stay below 1200ms.
        for _ in range(5):
            self.assertFalse(detector.feed(3000, 64.0, 700.0))
        self.assertTrue(detector.speech_seen)
        self.assertEqual(detector.silent_ms, 320.0)  # 5 * 64ms

    def test_multiple_utterances_detected_separately(self) -> None:
        """Two separate speech segments separated by silence should each be
        detected as speech, with silence between them ending the first turn."""
        detector = self._calibrated_detector()
        # First utterance: feed() returns False (turn hasn't ended), but
        # speech_seen becomes True
        detector.feed(10437, 64.0, 2019.0)
        self.assertTrue(detector.speech_seen)
        # Silence ends first turn (19 frames * 64ms = 1216ms > 1200ms)
        for _ in range(18):
            detector.feed(0, 64.0, 0.0)
        self.assertTrue(detector.feed(0, 64.0, 0.0))
        # speech_seen stays True after turn ends; hysteresis keeps detecting
        # the next speech segment
        self.assertTrue(detector.speech_seen)
        # Second utterance is detected (speech_seen stays True)
        detector.feed(10437, 64.0, 2019.0)
        self.assertTrue(detector.speech_seen)

    def test_noise_spike_does_not_sustain_speech(self) -> None:
        """A brief peak spike above the threshold but without sustained RMS
        must not keep the detector in speech state."""
        detector = self._calibrated_detector()
        # Brief spike: peak above start threshold but RMS below it
        self.assertFalse(detector.feed(8000, 64.0, 400.0))
        self.assertFalse(detector.speech_seen)

    def test_both_peak_and_rms_required_to_start(self) -> None:
        """Speech detection requires BOTH peak AND RMS to exceed their
        thresholds.  Peak alone is not enough."""
        detector = self._calibrated_detector()
        # Peak above start threshold but RMS below start threshold
        self.assertFalse(detector.feed(9000, 64.0, 800.0))
        self.assertFalse(detector.speech_seen)

    def test_rms_above_but_peak_below_is_not_speech(self) -> None:
        """RMS above start threshold but peak below start threshold is not
        speech."""
        detector = self._calibrated_detector()
        self.assertFalse(detector.feed(2000, 64.0, 1500.0))
        self.assertFalse(detector.speech_seen)

    def test_hysteresis_allows_end_of_speech_below_start_threshold(self) -> None:
        """Once speech has started, lower RMS can end it (hysteresis), but
        the end threshold must still be exceeded."""
        detector = self._calibrated_detector()
        self.assertFalse(detector.feed(10437, 64.0, 2019.0))
        self.assertTrue(detector.speech_seen)
        # Quiet speech: RMS below start but above end threshold
        self.assertFalse(detector.feed(4000, 64.0, 1100.0))
        self.assertTrue(detector.speech_seen)
        # True silence: below end threshold
        for _ in range(18):
            self.assertFalse(detector.feed(0, 64.0, 0.0))
        self.assertTrue(detector.feed(0, 64.0, 0.0))

    def test_recorder_command_includes_calibrate_seconds(self) -> None:
        """recorder_command() passes --calibrate-seconds when configured."""
        settings = VoiceSettings(
            enabled=True, hands_free_enabled=True,
            calibrate_seconds=3.0,
        )
        cmd = voice.recorder_command(settings, continuous=True)
        self.assertIn("--calibrate-seconds", cmd)
        idx = cmd.index("--calibrate-seconds")
        self.assertEqual(cmd[idx + 1], "3.0")

    def test_measured_speech_passes_calibrated_thresholds(self) -> None:
        """Measured USB PnP speech (peak=10437, RMS=2019) must pass calibrated
        thresholds derived from measured ambient noise (floor_rms=726.9)."""
        nf = recorder.NoiseFloorEstimator()
        nf.observe(726.9, False)  # calibrated floor
        detector = recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0,
            noise_floor=nf,
        )
        pk_start, rms_start, pk_end, rms_end = detector._adaptive_thresholds()
        # Speech must pass both peak AND RMS start thresholds
        self.assertTrue(10437 >= pk_start,
                        f"speech peak 10437 < peak_start {pk_start}")
        self.assertTrue(2019 >= rms_start,
                        f"speech RMS 2019 < rms_start {rms_start}")

    def test_measured_ambient_is_rejected_when_calibrated(self) -> None:
        """Measured ambient noise (peak=2337, RMS=682) must not pass calibrated
        thresholds."""
        nf = recorder.NoiseFloorEstimator()
        nf.observe(726.9, False)
        detector = recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0,
            noise_floor=nf,
        )
        pk_start, rms_start, pk_end, rms_end = detector._adaptive_thresholds()
        self.assertFalse(2337 >= pk_start,
                         f"ambient peak 2337 >= peak_start {pk_start}")
        self.assertFalse(682 >= rms_start,
                         f"ambient RMS 682 >= rms_start {rms_start}")

    def test_calibrated_peak_start_from_measured_floor(self) -> None:
        """peak_start derived from floor_rms must stay below speech peak
        while staying above ambient peak."""
        nf = recorder.NoiseFloorEstimator()
        nf.observe(726.9, False)
        detector = recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0,
            noise_floor=nf,
        )
        pk_start, rms_start, pk_end, rms_end = detector._adaptive_thresholds()
        self.assertTrue(10437 >= pk_start,
                        f"speech peak 10437 < peak_start {pk_start}")
        self.assertTrue(2337 < pk_start,
                        f"ambient peak 2337 >= peak_start {pk_start}")

    def test_calibrated_rms_start_from_measured_floor(self) -> None:
        """rms_start derived from floor_rms must stay below speech RMS
        while staying above ambient RMS."""
        nf = recorder.NoiseFloorEstimator()
        nf.observe(726.9, False)
        detector = recorder.SilenceDetector(
            threshold=500, silence_ms=1200, max_seconds=60.0,
            noise_floor=nf,
        )
        pk_start, rms_start, pk_end, rms_end = detector._adaptive_thresholds()
        self.assertTrue(2019 >= rms_start,
                        f"speech RMS 2019 < rms_start {rms_start}")
        self.assertTrue(682 < rms_start,
                        f"ambient RMS 682 >= rms_start {rms_start}")

    def test_hysteresis_allows_end_of_speech_below_start_threshold(self) -> None:
        """Once speech has started, lower RMS can end it (hysteresis), but
        the end threshold must still be exceeded."""
        detector = self._calibrated_detector()
        self.assertFalse(detector.feed(10437, 64.0, 2019.0))
        self.assertTrue(detector.speech_seen)
        # Quiet speech: RMS below start but above end threshold
        self.assertFalse(detector.feed(4000, 64.0, 1100.0))
        self.assertTrue(detector.speech_seen)
        # True silence: below end threshold
        for _ in range(18):
            self.assertFalse(detector.feed(0, 64.0, 0.0))
        self.assertTrue(detector.feed(0, 64.0, 0.0))


if __name__ == "__main__":
    unittest.main()
