"""Tests for the recorder's long-lived hands-free session.

One websocket and one microphone stream must serve many utterances. Each
silence boundary flushes the current segment; a structured transcript line is
emitted on stdout when the server's final result arrives.
"""
from __future__ import annotations

import contextlib
import io
import json
import queue
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import whisper_recorder as wr  # noqa: E402
from alan.config import VoiceSettings  # noqa: E402
from alan.voice import recorder_command  # noqa: E402


class ContinuousCommandTest(unittest.TestCase):
    def test_parse_args_exposes_continuous_mode(self):
        self.assertTrue(wr.parse_args(["--continuous"]).continuous)
        self.assertFalse(wr.parse_args([]).continuous)

    def test_command_builder_adds_the_flag_only_when_requested(self):
        self.assertNotIn("--continuous", recorder_command(VoiceSettings()))
        self.assertIn(
            "--continuous", recorder_command(VoiceSettings(), continuous=True)
        )


class UtteranceCollectorTest(unittest.TestCase):
    def test_finals_only_and_reset_for_the_next_utterance(self):
        collector = wr.UtteranceCollector()
        collector.add({"is_partial": True, "data": {"text": "hel"}})
        self.assertFalse(collector.complete)
        self.assertEqual(collector.text, "")

        collector.add({"is_partial": True, "data": {"text": "hello there"}})
        self.assertEqual(collector.text, "")

        collector.add({"is_partial": False, "data": {"text": "hello there"}})
        self.assertTrue(collector.complete)
        self.assertEqual(collector.text, "hello there")

        collector.reset()
        self.assertFalse(collector.complete)
        self.assertEqual(collector.text, "")

    def test_empty_final_is_still_complete(self):
        collector = wr.UtteranceCollector()
        collector.add({"is_partial": False, "data": {"text": "  "}})
        self.assertTrue(collector.complete)
        self.assertEqual(collector.text, "")


class _FakeStream:
    def __init__(self, frames):
        self.frames = list(frames)

    def read(self, _count, exception_on_overflow=False):
        if self.frames:
            return self.frames.pop(0)
        return b"\x00" * 2048

    def close(self):
        pass


class ContinuousMainTest(unittest.TestCase):
    def test_one_session_flushes_each_utterance_and_emits_transcripts(self):
        speech = b"\xff\x00" * 1024
        silence = b"\x00" * 2048
        results = queue.Queue()
        state = {"stop": False, "flushes": 0}

        class FakeWebSocket:
            WebSocketException = Exception
            ABNF = types.SimpleNamespace(OPCODE_BINARY=2)

            def __init__(self):
                self.sent_text = []
                self.sent_binary = []
                self.closed = False

            def send(self, payload, opcode=None):
                if isinstance(payload, str):
                    self.sent_text.append(payload)
                    message = json.loads(payload)
                    if message.get("type") == "flush":
                        state["flushes"] += 1
                        state["stop"] = True
                        results.put({
                            "is_partial": False,
                            "data": {"text": "hello Alan"},
                            "time": 12.0,
                        })
                else:
                    self.sent_binary.append(payload)

            def recv(self):
                try:
                    return json.dumps(results.get_nowait())
                except queue.Empty:
                    raise TimeoutError("idle")

            def close(self):
                self.closed = True

        ws = FakeWebSocket()
        fake_module = types.SimpleNamespace(
            create_connection=lambda *_args, **_kwargs: ws,
            WebSocketException=FakeWebSocket.WebSocketException,
            ABNF=FakeWebSocket.ABNF,
        )
        fake_audio = mock.Mock()
        fake_audio.get_device_info_by_index.return_value = {"name": "fake mic"}

        def stop_request(_path):
            return "stop" if state["stop"] else ""

        stdout = io.StringIO()
        stderr = io.StringIO()
        patchers = [
            mock.patch.object(wr, "check_ready", return_value={"models": ["tiny.en.pt"]}),
            mock.patch.object(wr, "_open_stream",
                              return_value=(fake_audio, _FakeStream([speech] + [silence] * 4), 0)),
            mock.patch.object(wr, "stop_request", side_effect=stop_request),
            mock.patch.dict(sys.modules, {"websocket": fake_module}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = wr.main([
                "--continuous",
                "--url", "ws://127.0.0.1:8181/ws",
                "--model", "tiny.en.pt",
                "--silence-ms", "200",
            ])

        self.assertEqual(code, wr.EXIT_OK)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        transcripts = [line["text"] for line in lines if line.get("type") == "transcript"]
        self.assertEqual(transcripts, ["hello Alan"])

        controls = [json.loads(text)["type"] for text in ws.sent_text]
        self.assertEqual(controls.count("start"), 1)
        self.assertGreaterEqual(controls.count("flush"), 1)
        self.assertTrue(ws.closed)

    def test_stop_during_final_drain_does_not_wait_for_the_deadline(self):
        speech = b"\xff\x00" * 1024
        silence = b"\x00" * 2048
        results = queue.Queue()
        state = {"flushed": False}

        class FakeWebSocket:
            WebSocketException = Exception
            ABNF = types.SimpleNamespace(OPCODE_BINARY=2)

            def __init__(self):
                self.sent_text = []
                self.closed = False

            def send(self, payload, opcode=None):
                if isinstance(payload, str):
                    self.sent_text.append(payload)
                    if json.loads(payload).get("type") == "flush":
                        # No final arrives. Stop is requested while the final
                        # drain is pending; the recorder must exit promptly.
                        state["flushed"] = True

            def recv(self):
                try:
                    return json.dumps(results.get_nowait())
                except queue.Empty:
                    raise TimeoutError("idle")

            def close(self):
                self.closed = True

        ws = FakeWebSocket()
        fake_module = types.SimpleNamespace(
            create_connection=lambda *_args, **_kwargs: ws,
            WebSocketException=FakeWebSocket.WebSocketException,
            ABNF=FakeWebSocket.ABNF,
        )
        fake_audio = mock.Mock()
        fake_audio.get_device_info_by_index.return_value = {"name": "fake mic"}

        def stop_request(_path):
            return "stop" if state["flushed"] else ""

        stdout = io.StringIO()
        stderr = io.StringIO()
        patchers = [
            mock.patch.object(wr, "check_ready", return_value={"models": ["tiny.en.pt"]}),
            mock.patch.object(wr, "_open_stream",
                              return_value=(fake_audio, _FakeStream([speech] + [silence] * 4), 0)),
            mock.patch.object(wr, "stop_request", side_effect=stop_request),
            mock.patch.object(wr, "final_drain_timeout", return_value=1.0),
            mock.patch.dict(sys.modules, {"websocket": fake_module}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        outcome: dict[str, int] = {}

        def run():
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                outcome["code"] = wr.main([
                    "--continuous",
                    "--url", "ws://127.0.0.1:8181/ws",
                    "--model", "tiny.en.pt",
                    "--silence-ms", "200",
                ])

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout=0.5)

        self.assertFalse(
            thread.is_alive(), "stop waited for the final-drain deadline"
        )
        self.assertEqual(outcome.get("code"), wr.EXIT_OK)
        self.assertTrue(ws.closed)


if __name__ == "__main__":
    unittest.main()
