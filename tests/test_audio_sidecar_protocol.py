"""Phase 2B-8R: AudioEngine <-> Audio I/O sidecar protocol regression tests.

All tests are deterministic and hardware-free.  The sidecar module is imported
with stub ``pyaudio``/``websockets`` modules because those dependencies live
only in ``env\\audio\\python`` (ADR-003).  No physical stream is ever opened:
capture/playback start methods are mocked.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_engine import AudioEngine, PROTOCOL_VERSION  # noqa: E402
from alan.audio_coordinator import AudioCoordinator  # noqa: E402

# --- Import the sidecar without installing its dependencies in main .venv ---
_pyaudio_stub = types.ModuleType("pyaudio")
_pyaudio_stub.paInt16 = 8
_pyaudio_stub.paContinue = 0
_pyaudio_stub.PyAudio = object
_pyaudio_stub.Stream = object
_websockets_stub = types.ModuleType("websockets")
_websockets_stub.serve = lambda *args, **kwargs: None
_original_modules = {
    name: sys.modules.get(name) for name in ("pyaudio", "websockets")
}
sys.modules["pyaudio"] = _pyaudio_stub
sys.modules["websockets"] = _websockets_stub
try:
    import audio_sidecar as sidecar_mod  # noqa: E402
finally:
    for _name, _module in _original_modules.items():
        if _module is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _module

TOKEN = "test-sidecar-token"


class FakeServerWS:
    """Minimal async WebSocket server-side peer for sidecar handler tests."""

    def __init__(self, messages=()) -> None:
        self._messages = list(messages)
        self.sent: list[bytes | str] = []

    async def send(self, message) -> None:
        self.sent.append(message)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


def sent_controls(ws: FakeServerWS) -> list[dict]:
    return [json.loads(m) for m in ws.sent if isinstance(m, str)]


def sent_binary(ws: FakeServerWS) -> list[bytes]:
    return [m for m in ws.sent if isinstance(m, bytes)]


def hello_msg(request_id: str = "r-hello", token: str = TOKEN) -> dict:
    return {
        "type": "hello",
        "protocol_version": PROTOCOL_VERSION,
        "token": token,
        "request_id": request_id,
    }


def control(msg_type: str, request_id: str, **extra) -> dict:
    payload = {"type": msg_type, "token": TOKEN, "request_id": request_id}
    payload.update(extra)
    return payload


def make_sidecar() -> sidecar_mod.AudioSidecar:
    """Create a sidecar with mocked physical stream owners."""
    sidecar = sidecar_mod.AudioSidecar()
    sidecar._auth_token = TOKEN

    def start_capture(client_id: str, **kwargs) -> str:
        sidecar._capture_session_id = client_id
        return client_id

    def start_playback(client_id: str, **kwargs) -> str:
        sidecar._playback_session_id = client_id
        return client_id

    sidecar.start_capture = mock.Mock(side_effect=start_capture)  # type: ignore[method-assign]
    sidecar.start_playback = mock.Mock(side_effect=start_playback)  # type: ignore[method-assign]
    sidecar.stop_capture = mock.Mock(  # type: ignore[method-assign]
        side_effect=lambda: setattr(sidecar, "_capture_session_id", None)
    )
    sidecar.stop_playback = mock.Mock(  # type: ignore[method-assign]
        side_effect=lambda: setattr(sidecar, "_playback_session_id", None)
    )
    sidecar.submit_playback_pcm = mock.Mock()  # type: ignore[method-assign]
    return sidecar


class EngineFakeWS:
    """Fake WebSocketClient used by AudioEngine tests."""

    def __init__(self, responder=None) -> None:
        self.sent: list[tuple[str, object]] = []
        self._connected = False
        self.closed = False
        self.responder = responder
        self.engine: AudioEngine | None = None

    def attach(self, engine: AudioEngine) -> "EngineFakeWS":
        self.engine = engine
        return self

    def connect(self) -> None:
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected and not self.closed

    def send_text(self, text: str) -> None:
        payload = json.loads(text)
        self.sent.append(("text", payload))
        if self.responder is not None:
            reply = self.responder(payload)
            if reply is not None and self.engine is not None:
                self.engine._on_ws_message(json.dumps(reply).encode("utf-8"), False)

    def send_binary(self, data: bytes) -> None:
        self.sent.append(("binary", data))

    def close(self) -> None:
        self.closed = True
        self._connected = False
        if self.engine is not None:
            self.engine._on_ws_close()

    def controls(self) -> list[dict]:
        return [payload for kind, payload in self.sent if kind == "text"]


def valid_ack(payload: dict, **extra) -> dict:
    reply = {
        "type": "hello.ack",
        "status": "ok",
        "protocol_version": PROTOCOL_VERSION,
        "client_id": "authenticated-client",
        "sidecar_id": "sidecar-1",
        "request_id": payload["request_id"],
    }
    reply.update(extra)
    return reply


class EngineTestBase(unittest.TestCase):
    """Shared token-file setup for AudioEngine-side tests."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.token_path = Path(self._tmp.name) / "audio-sidecar.token"
        self.token_path.write_text(TOKEN, encoding="utf-8")
        self._token_patch = mock.patch(
            "alan.audio_engine.AUDIO_TOKEN_FILE", self.token_path
        )
        self._token_patch.start()
        self.addCleanup(self._token_patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def make_engine(self, responder=None) -> tuple[AudioEngine, EngineFakeWS]:
        engine = AudioEngine(coordinator=AudioCoordinator())
        engine.start(mode="exclusive")
        ws = EngineFakeWS(responder=responder).attach(engine)
        return engine, ws

    def connect(self, engine: AudioEngine, ws: EngineFakeWS) -> bool:
        with mock.patch("alan.audio_engine.WebSocketClient", return_value=ws):
            return engine.connect()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


class TestSidecarAuthentication(unittest.TestCase):
    def test_valid_token_accepted(self):
        sidecar = make_sidecar()
        ws = FakeServerWS([json.dumps(hello_msg())])
        asyncio.run(sidecar._handler(ws))
        ack = sent_controls(ws)[0]
        self.assertEqual("hello.ack", ack["type"])
        self.assertEqual("ok", ack["status"])
        self.assertTrue(ack["client_id"])
        self.assertEqual("r-hello", ack["request_id"])

    def test_missing_token_rejected(self):
        sidecar = make_sidecar()
        msg = hello_msg()
        del msg["token"]
        ws = FakeServerWS([json.dumps(msg)])
        asyncio.run(sidecar._handler(ws))
        error = sent_controls(ws)[0]
        self.assertEqual("unauthorized", error["code"])
        self.assertEqual("r-hello", error["request_id"])
        sidecar.start_capture.assert_not_called()

    def test_invalid_token_rejected(self):
        sidecar = make_sidecar()
        ws = FakeServerWS([json.dumps(hello_msg(token="wrong"))])
        asyncio.run(sidecar._handler(ws))
        error = sent_controls(ws)[0]
        self.assertEqual("unauthorized", error["code"])

    def test_controls_require_token_after_hello(self):
        sidecar = make_sidecar()
        start = control("capture.start", "r2")
        del start["token"]
        ws = FakeServerWS([json.dumps(hello_msg()), json.dumps(start)])
        asyncio.run(sidecar._handler(ws))
        frames = sent_controls(ws)
        self.assertEqual("hello.ack", frames[0]["type"])
        self.assertEqual("unauthorized", frames[1]["code"])
        self.assertEqual("r2", frames[1]["request_id"])
        sidecar.start_capture.assert_not_called()


class TestEngineAuthentication(EngineTestBase):
    def test_valid_token_is_accepted_and_hello_carries_it(self):
        engine, ws = self.make_engine(responder=valid_ack)
        self.assertTrue(self.connect(engine, ws))
        self.assertTrue(engine.sidecar_connected())
        hello = ws.controls()[0]
        self.assertEqual("hello", hello["type"])
        self.assertEqual(TOKEN, hello["token"])
        self.assertEqual("authenticated-client", engine._client_id)

    def test_subsequent_controls_include_correct_token(self):
        def responder(payload):
            if payload["type"] == "hello":
                return valid_ack(payload)
            self.assertEqual(TOKEN, payload.get("token"))
            return {
                "type": "capture.started",
                "session_id": "s-capture",
                "request_id": payload["request_id"],
            }

        engine, ws = self.make_engine(responder=responder)
        self.assertTrue(self.connect(engine, ws))
        tid = threading.get_ident()
        self.assertTrue(engine.reserve_mic(tid))
        capture = [c for c in ws.controls() if c["type"] == "capture.start"][0]
        self.assertEqual(TOKEN, capture["token"])
        self.assertNotIn("client_id", capture)
        self.assertEqual("s-capture", engine._capture_session_id)

    def test_missing_token_file_causes_connection_failure(self):
        self.token_path.unlink()
        engine, ws = self.make_engine(responder=valid_ack)
        self.assertFalse(self.connect(engine, ws))
        self.assertFalse(engine.sidecar_connected())
        self.assertEqual([], ws.sent)
        self.assertIsNone(engine._auth_token)
        self.assertIsNone(engine._client_id)
        # Fail closed before constructing/connecting a socket at all.
        self.assertFalse(ws.closed)
        self.assertFalse(ws.is_connected())

    def test_empty_token_file_causes_connection_failure(self):
        self.token_path.write_text("   \n", encoding="utf-8")
        engine, ws = self.make_engine(responder=valid_ack)
        self.assertFalse(self.connect(engine, ws))
        self.assertEqual([], ws.sent)


# ---------------------------------------------------------------------------
# Handshake
# ---------------------------------------------------------------------------


class TestHandshake(EngineTestBase):
    def test_hello_is_sent_after_connect_and_valid_ack_succeeds(self):
        order: list[str] = []

        def responder(payload):
            order.append("hello")
            return valid_ack(payload)

        engine, ws = self.make_engine(responder=responder)
        original_connect = ws.connect

        def traced_connect():
            order.append("connect")
            original_connect()

        ws.connect = traced_connect  # type: ignore[method-assign]
        self.assertTrue(self.connect(engine, ws))
        self.assertEqual(["connect", "hello"], order)

    def test_missing_ack_fails(self):
        engine, ws = self.make_engine(responder=lambda payload: None)
        self.assertFalse(self.connect(engine, ws))
        self.assertTrue(ws.closed)
        self.assertIsNone(engine._auth_token)
        self.assertIsNone(engine._client_id)

    def test_unauthorized_ack_fails(self):
        def responder(payload):
            return {
                "type": "error",
                "code": "unauthorized",
                "message": "bad token",
                "request_id": payload["request_id"],
            }

        engine, ws = self.make_engine(responder=responder)
        self.assertFalse(self.connect(engine, ws))
        self.assertTrue(ws.closed)
        self.assertFalse(engine.sidecar_connected())
        self.assertIsNone(engine._auth_token)
        self.assertIsNone(engine._client_id)

    def test_incorrect_protocol_version_fails(self):
        def responder(payload):
            return valid_ack(payload, protocol_version=99)

        engine, ws = self.make_engine(responder=responder)
        self.assertFalse(self.connect(engine, ws))
        self.assertTrue(ws.closed)

    def test_incorrect_request_id_fails(self):
        def responder(payload):
            return valid_ack(payload, request_id="wrong-id")

        engine, ws = self.make_engine(responder=responder)
        self.assertFalse(self.connect(engine, ws))
        self.assertTrue(ws.closed)

    def test_failed_handshake_clears_pending_requests(self):
        def responder(payload):
            return {"type": "hello.ack", "status": "error", "request_id": "wrong"}

        engine, ws = self.make_engine(responder=responder)
        self.assertFalse(self.connect(engine, ws))
        self.assertEqual({}, engine._pending_requests)
        self.assertIsNone(engine._auth_token)
        self.assertIsNone(engine._client_id)
        self.assertFalse(engine._ws_connected)


# ---------------------------------------------------------------------------
# Request correlation
# ---------------------------------------------------------------------------


class TestRequestCorrelation(EngineTestBase):
    def test_all_control_responses_echo_request_id(self):
        sidecar = make_sidecar()
        context: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS()
        messages = [
            hello_msg("r1"),
            control("capture.start", "r2"),
            control("capture.stop", "r3"),
            control("playback.start", "r4"),
            control("playback.stop", "r5"),
            control("shutdown", "r6"),
        ]

        async def run():
            with mock.patch("asyncio.get_event_loop") as loop:
                loop.return_value.call_later = mock.Mock()
                for message in messages:
                    await sidecar._control_message(ws, json.dumps(message), context)

        asyncio.run(run())
        frames = sent_controls(ws)
        self.assertEqual(
            ["hello.ack", "capture.started", "capture.stopped",
             "playback.started", "playback.stopped", "shutdown.ack"],
            [frame["type"] for frame in frames],
        )
        for frame, expected in zip(frames, ["r1", "r2", "r3", "r4", "r5", "r6"]):
            self.assertEqual(expected, frame["request_id"])

    def test_error_responses_preserve_request_ids(self):
        sidecar = make_sidecar()
        sidecar.start_capture.side_effect = sidecar_mod.SidecarAlreadyRunning("busy")
        context: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS()

        async def run():
            await sidecar._control_message(
                ws, json.dumps(hello_msg()), context
            )
            await sidecar._control_message(
                ws, '{"type":"capture.start","token":"wrong","request_id":"e1"}', context
            )
            await sidecar._control_message(
                ws,
                json.dumps(control("capture.start", "e2")),
                context,
            )
            await sidecar._control_message(
                ws, '{"type":"bogus","token":"' + TOKEN + '","request_id":"e3"}', context
            )
            await sidecar._control_message(
                ws, '{"type":"capture.start","token":"' + TOKEN + '",'
                    '"request_id":"e4", broken}', context
            )

        asyncio.run(run())
        errors = [f for f in sent_controls(ws) if f["type"] == "error"]
        self.assertEqual(
            ["unauthorized", "capture_busy", "unknown_control", "bad_json"],
            [error["code"] for error in errors],
        )
        self.assertEqual(["e1", "e2", "e3", "e4"],
                         [error["request_id"] for error in errors])

    def test_concurrent_requests_receive_their_own_responses(self):
        engine, ws = self.make_engine()
        self.assertTrue(self.connect_with_ack(engine, ws))
        results: dict[str, dict | None] = {}
        ready = threading.Event()

        def call(request_id: str, msg_type: str):
            def wait_for_send():
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if any(c.get("request_id") == request_id for c in ws.controls()):
                        return True
                    time.sleep(0.005)
                return False

            results[request_id] = engine._send_control(
                {"type": msg_type, "request_id": request_id},
                timeout=2.0,
                allow_reconnect=False,
            )
            ready.set()

        threads = [
            threading.Thread(target=call, args=("rA", "capture.start")),
            threading.Thread(target=call, args=("rB", "playback.start")),
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(ws.controls()) < 3:
            time.sleep(0.005)
        # Deliver B before A to prove correlation is by request id.
        engine._on_ws_message(json.dumps({
            "type": "playback.started", "session_id": "pb", "request_id": "rB",
        }).encode(), False)
        engine._on_ws_message(json.dumps({
            "type": "capture.started", "session_id": "ca", "request_id": "rA",
        }).encode(), False)
        for thread in threads:
            thread.join(timeout=3.0)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual("pb", results["rB"]["session_id"])
        self.assertEqual("ca", results["rA"]["session_id"])

    def test_unsolicited_notification_does_not_complete_pending_request(self):
        engine, ws = self.make_engine()
        self.assertTrue(self.connect_with_ack(engine, ws))
        outcome: list[dict | None] = []

        def call():
            outcome.append(engine._send_control(
                {"type": "capture.start"}, timeout=2.0, allow_reconnect=False
            ))

        thread = threading.Thread(target=call)
        thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(ws.controls()) < 2:
            time.sleep(0.005)
        engine._on_ws_message(json.dumps({
            "type": "capture.started", "session_id": "unsolicited",
        }).encode(), False)
        self.assertEqual("unsolicited", engine._capture_session_id)
        self.assertEqual([], outcome)
        engine._on_ws_message(json.dumps({
            "type": "capture.started", "session_id": "correlated", "request_id": "r-unknown",
        }).encode(), False)
        self.assertEqual([], outcome)  # no pending request with that id
        # Complete the real request using the id actually sent.
        sent_id = [c["request_id"] for c in ws.controls() if c["type"] == "capture.start"][0]
        engine._on_ws_message(json.dumps({
            "type": "capture.started", "session_id": "real", "request_id": sent_id,
        }).encode(), False)
        thread.join(timeout=3.0)
        self.assertEqual("real", outcome[0]["session_id"])

    def connect_with_ack(self, engine: AudioEngine, ws: EngineFakeWS) -> bool:
        original_responder = ws.responder
        ws.responder = valid_ack
        try:
            return self.connect(engine, ws)
        finally:
            ws.responder = original_responder


# ---------------------------------------------------------------------------
# Client identity and session ownership
# ---------------------------------------------------------------------------


class TestClientOwnership(unittest.TestCase):
    def test_authenticated_identity_is_retained_by_handler(self):
        sidecar = make_sidecar()
        released: list[str] = []

        async def record_release(client_id: str) -> None:
            released.append(client_id)

        sidecar._release_client = record_release  # type: ignore[method-assign]
        ws = FakeServerWS([json.dumps(hello_msg())])
        asyncio.run(sidecar._handler(ws))
        ack = sent_controls(ws)[0]
        self.assertTrue(ack["client_id"])
        self.assertEqual([ack["client_id"]], released)

    def test_capture_and_playback_use_authenticated_identity(self):
        sidecar = make_sidecar()
        context: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS()
        messages = [
            hello_msg(),
            control("capture.start", "r2", client_id="attacker"),
            control("playback.start", "r3", client_id="attacker"),
        ]

        async def run():
            for message in messages:
                await sidecar._control_message(ws, json.dumps(message), context)

        asyncio.run(run())
        client_id = context["client_id"]
        self.assertNotEqual("attacker", client_id)
        sidecar.start_capture.assert_called_once()
        self.assertEqual(client_id, sidecar.start_capture.call_args.kwargs["client_id"])
        self.assertEqual(client_id, sidecar.start_playback.call_args.kwargs["client_id"])

    def test_disconnect_releases_sessions_and_client_registry_entry(self):
        sidecar = make_sidecar()
        ws = FakeServerWS([
            json.dumps(hello_msg()),
            json.dumps(control("capture.start", "r2")),
            json.dumps(control("playback.start", "r3")),
        ])
        asyncio.run(sidecar._handler(ws))
        client_id = sent_controls(ws)[0]["client_id"]
        sidecar.stop_capture.assert_called_once()
        sidecar.stop_playback.assert_called_once()
        self.assertNotIn(client_id, sidecar._clients)

    def test_second_client_cannot_release_another_clients_sessions(self):
        sidecar = make_sidecar()
        context_a: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        context_b: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS([json.dumps(hello_msg("a")), json.dumps(hello_msg("b"))])
        asyncio.run(sidecar._handler(ws))
        # _handler uses one context; drive two explicit contexts instead.
        ws2 = FakeServerWS()
        asyncio.run(sidecar._control_message(ws2, json.dumps(hello_msg("ha")), context_a))
        asyncio.run(sidecar._control_message(ws2, json.dumps(hello_msg("hb")), context_b))
        asyncio.run(sidecar._control_message(
            ws2, json.dumps(control("capture.start", "ca")), context_a
        ))
        sidecar.stop_capture.reset_mock()
        asyncio.run(sidecar._control_message(
            ws2, json.dumps(control("capture.stop", "cb")), context_b
        ))
        error = [f for f in sent_controls(ws2) if f.get("code") == "not_owner"][-1]
        self.assertEqual("cb", error["request_id"])
        sidecar.stop_capture.assert_not_called()
        self.assertNotEqual(context_a["client_id"], context_b["client_id"])

    def test_reconnect_receives_new_identity(self):
        sidecar = make_sidecar()
        first: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        second: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS()
        asyncio.run(sidecar._control_message(ws, json.dumps(hello_msg("h1")), first))
        asyncio.run(sidecar._control_message(ws, json.dumps(hello_msg("h2")), second))
        frames = sent_controls(ws)
        self.assertNotEqual(frames[0]["client_id"], frames[1]["client_id"])


# ---------------------------------------------------------------------------
# Binary PCM authentication
# ---------------------------------------------------------------------------


class TestBinaryPcm(unittest.TestCase):
    def test_unauthenticated_binary_pcm_is_rejected(self):
        sidecar = make_sidecar()
        context: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS()
        asyncio.run(sidecar._pcm_message(ws, b"\x01\x02", context))
        error = sent_controls(ws)[0]
        self.assertEqual("unauthorized", error["code"])
        sidecar.submit_playback_pcm.assert_not_called()

    def test_pcm_requires_hello_before_playback_session(self):
        sidecar = make_sidecar()
        context: dict[str, object] = {"client_id": None, "authenticated": False, "capture_task": None}
        ws = FakeServerWS()
        asyncio.run(sidecar._control_message(
            ws, json.dumps(control("capture.start", "r1")), context
        ))
        asyncio.run(sidecar._pcm_message(ws, b"\x01\x02", context))
        self.assertEqual("unauthorized", sent_controls(ws)[0]["code"])
        sidecar.submit_playback_pcm.assert_not_called()

    def test_pcm_accepted_only_for_owning_playback_session(self):
        sidecar = make_sidecar()
        owner: dict[str, object] = {
            "client_id": "owner", "authenticated": True, "capture_task": None,
        }
        intruder: dict[str, object] = {
            "client_id": "intruder", "authenticated": True, "capture_task": None,
        }
        sidecar._playback_session_id = "owner"
        ws = FakeServerWS()
        asyncio.run(sidecar._pcm_message(ws, b"other", intruder))
        sidecar.submit_playback_pcm.assert_not_called()
        asyncio.run(sidecar._pcm_message(ws, b"mine", owner))
        sidecar.submit_playback_pcm.assert_called_once_with(b"mine")

    def test_playback_buffer_budget_follows_speaker_rate(self):
        sidecar = sidecar_mod.AudioSidecar()
        sidecar.start_pyaudio = mock.Mock()  # type: ignore[method-assign]
        stream = mock.Mock()
        pa = mock.Mock()
        pa.open.return_value = stream
        sidecar._pa = pa
        try:
            sidecar.start_playback(
                "client", sample_rate=22050, channels=1, frames_per_buffer=1024
            )
            expected = int(
                sidecar_mod.PLAYBACK_BUFFER_SECONDS
                * sidecar_mod.SAMPLE_WIDTH
                * 1
                * 22050
            )
            self.assertEqual(expected, sidecar._playback_buffer_max_bytes)
        finally:
            sidecar.stop_playback()

    def test_playback_buffer_bound_does_not_crash_on_drop(self):
        sidecar = sidecar_mod.AudioSidecar()
        sidecar._playback_buffer_max_bytes = 4
        sidecar.submit_playback_pcm(b"aaaa")
        sidecar.submit_playback_pcm(b"bbbb")  # would hit old.data AttributeError
        self.assertEqual(4, sidecar._playback_buffer_bytes)
        self.assertEqual(1, sidecar._playback_frames_dropped)


# ---------------------------------------------------------------------------
# AudioEngine response-driven state
# ---------------------------------------------------------------------------


class TestEngineResponseState(EngineTestBase):
    def test_capture_start_and_stop_update_state(self):
        def responder(payload):
            if payload["type"] == "hello":
                return valid_ack(payload)
            msg_type = payload["type"]
            if msg_type == "capture.stop":
                return {"type": "capture.stopped", "request_id": payload["request_id"]}
            return {
                "type": "capture.started", "session_id": "cap-1",
                "request_id": payload["request_id"],
            }

        engine, ws = self.make_engine(responder=responder)
        self.assertTrue(self.connect(engine, ws))
        tid = threading.get_ident()
        self.assertTrue(engine.reserve_mic(tid))
        self.assertEqual("cap-1", engine._capture_session_id)
        self.assertTrue(engine.release_mic(tid))
        self.assertIsNone(engine._capture_session_id)

    def test_playback_start_and_stop_update_state(self):
        def responder(payload):
            if payload["type"] == "hello":
                return valid_ack(payload)
            if payload["type"] == "playback.stop":
                return {"type": "playback.stopped", "request_id": payload["request_id"]}
            return {
                "type": "playback.started", "session_id": "play-1",
                "request_id": payload["request_id"],
            }

        engine, ws = self.make_engine(responder=responder)
        self.assertTrue(self.connect(engine, ws))
        tid = threading.get_ident()
        self.assertTrue(engine.reserve_tts(tid))
        self.assertEqual("play-1", engine._playback_session_id)
        self.assertTrue(engine.release_tts(tid))
        self.assertIsNone(engine._playback_session_id)

    def test_failed_requests_do_not_mark_sessions_active(self):
        def responder(payload):
            if payload["type"] == "hello":
                return valid_ack(payload)
            return {
                "type": "error", "code": "capture_busy", "message": "busy",
                "request_id": payload["request_id"],
            }

        engine, ws = self.make_engine(responder=responder)
        self.assertTrue(self.connect(engine, ws))
        tid = threading.get_ident()
        self.assertTrue(engine.reserve_mic(tid))  # logical ownership preserved
        self.assertIsNone(engine._capture_session_id)
        self.assertIsNone(engine._playback_session_id)
        self.assertEqual(tid, engine.mic_owner())


# ---------------------------------------------------------------------------
# Phase 2B-8R final cleanup
# ---------------------------------------------------------------------------


class FakeCaptureStream:
    def stop_stream(self) -> None:
        return None

    def close(self) -> None:
        return None


class FakeCapturePyAudio:
    """Capture only the PyAudio callback; never opens a physical device."""

    def __init__(self) -> None:
        self.callback = None
        self.stream = FakeCaptureStream()

    def open(self, **kwargs):
        self.callback = kwargs["stream_callback"]
        return self.stream


class ObservedCondition(threading.Condition):
    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.waiting.set()
        return super().wait(timeout)


def make_capture_sidecar() -> tuple[sidecar_mod.AudioSidecar, FakeCapturePyAudio]:
    sidecar = sidecar_mod.AudioSidecar()
    fake_pa = FakeCapturePyAudio()
    sidecar.start_pyaudio = mock.Mock(  # type: ignore[method-assign]
        side_effect=lambda: setattr(sidecar, "_pa", fake_pa)
    )
    with mock.patch.dict(sys.modules, {"pyaudio": _pyaudio_stub}):
        sidecar.start_capture(client_id="capture-client")
    return sidecar, fake_pa


def oversized_control(request_id: str | None = None) -> str:
    text = '{"type":"capture.start","token":"' + TOKEN + '"'
    if request_id is not None:
        text += ',"request_id":"' + request_id + '"'
    text += ',"padding":"' + ("x" * sidecar_mod.MAX_MESSAGE_SIZE) + '"}'
    return text


class TestCaptureBufferFinalCleanup(unittest.TestCase):
    def setUp(self) -> None:
        # The PyAudio callback imports pyaudio lazily; keep the stub installed
        # for the whole test so invoking the captured callback stays hardware-free.
        patcher = mock.patch.dict(sys.modules, {"pyaudio": _pyaudio_stub})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_capture_buffer_has_one_condition_and_no_second_lock(self):
        sidecar = sidecar_mod.AudioSidecar()
        self.assertFalse(hasattr(sidecar, "_capture_buffer_lock"))
        self.assertIsInstance(sidecar._capture_condition, threading.Condition)

    def test_concurrent_capture_callback_and_retrieval_do_not_deadlock(self):
        sidecar, fake_pa = make_capture_sidecar()
        self.addCleanup(sidecar.stop_capture)
        count = 200
        sidecar._capture_buffer_max_frames = count + 10
        expected = [index.to_bytes(2, "little") for index in range(count)]
        received: list[bytes] = []
        errors: list[Exception] = []
        produced = threading.Event()

        def produce() -> None:
            try:
                for frame in expected:
                    fake_pa.callback(frame, 1024, {}, 0)
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append(exc)
            finally:
                produced.set()

        def consume() -> None:
            try:
                while not produced.is_set() or len(received) < count:
                    frame = sidecar.get_capture_frame(timeout=0.2)
                    if frame is not None:
                        received.append(frame)
            except Exception as exc:  # pragma: no cover - failure reporting
                errors.append(exc)

        producer = threading.Thread(target=produce)
        consumer = threading.Thread(target=consume)
        producer.start()
        consumer.start()
        producer.join(timeout=5)
        consumer.join(timeout=5)

        self.assertFalse(producer.is_alive())
        self.assertFalse(consumer.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(expected, received)
        self.assertEqual(
            {
                "session_id": "capture-client",
                "frames_sent": count,
                "frames_dropped": 0,
                "buffer_frames": 0,
                "active": True,
            },
            sidecar.capture_stats(),
        )

    def test_bounded_buffer_and_stop_clear_use_same_condition(self):
        sidecar, fake_pa = make_capture_sidecar()
        maximum = sidecar._capture_buffer_max_frames
        for index in range(maximum + 3):
            fake_pa.callback(index.to_bytes(2, "little"), 1024, {}, 0)

        stats = sidecar.capture_stats()
        self.assertEqual(maximum + 3, stats["frames_sent"])
        self.assertEqual(3, stats["frames_dropped"])
        self.assertEqual(maximum, stats["buffer_frames"])
        self.assertEqual((3).to_bytes(2, "little"), sidecar.get_capture_frame())

        sidecar.stop_capture()
        self.assertEqual(
            {
                "session_id": None,
                "frames_sent": 0,
                "frames_dropped": 0,
                "buffer_frames": 0,
                "active": False,
            },
            sidecar.capture_stats(),
        )

    def test_stop_capture_wakes_a_waiting_reader(self):
        sidecar = sidecar_mod.AudioSidecar()
        observed = ObservedCondition()
        sidecar._capture_condition = observed
        result: list[bytes | None] = []

        def wait_for_frame() -> None:
            result.append(sidecar.get_capture_frame(timeout=5))

        reader = threading.Thread(target=wait_for_frame)
        reader.start()
        try:
            self.assertTrue(observed.waiting.wait(timeout=2))
            sidecar.stop_capture()
            reader.join(timeout=2)
            self.assertFalse(reader.is_alive())
            self.assertEqual([None], result)
        finally:
            if reader.is_alive():  # pragma: no cover - failure cleanup
                reader.join(timeout=6)


class TestOversizedFrameFinalCleanup(unittest.TestCase):
    def test_oversized_control_echoes_recovered_request_id(self):
        sidecar = make_sidecar()
        ws = FakeServerWS([oversized_control("r-oversized")])
        asyncio.run(sidecar._handler(ws))
        payload = sent_controls(ws)[0]
        self.assertEqual("error", payload["type"])
        self.assertEqual("message_too_large", payload["code"])
        self.assertEqual("r-oversized", payload["request_id"])

    def test_oversized_control_without_request_id_has_no_correlation(self):
        sidecar = make_sidecar()
        ws = FakeServerWS([oversized_control()])
        asyncio.run(sidecar._handler(ws))
        self.assertNotIn("request_id", sent_controls(ws)[0])

    def test_recovered_request_id_is_bounded(self):
        sidecar = make_sidecar()
        ws = FakeServerWS([oversized_control("a" * 64)])
        asyncio.run(sidecar._handler(ws))
        self.assertEqual("a" * 64, sent_controls(ws)[0]["request_id"])

        sidecar = make_sidecar()
        ws = FakeServerWS([oversized_control("b" * 65)])
        asyncio.run(sidecar._handler(ws))
        self.assertNotIn("request_id", sent_controls(ws)[0])

    def test_oversized_binary_never_invents_request_id(self):
        sidecar = make_sidecar()
        oversized_pcm = (
            b'{"request_id":"r-binary"}' + b"x" * sidecar_mod.MAX_MESSAGE_SIZE
        )
        ws = FakeServerWS([oversized_pcm])
        asyncio.run(sidecar._handler(ws))
        payload = sent_controls(ws)[0]
        self.assertEqual("message_too_large", payload["code"])
        self.assertNotIn("request_id", payload)

    def test_normal_controls_still_work_after_oversized_control(self):
        sidecar = make_sidecar()
        ws = FakeServerWS(
            [oversized_control("r-oversized"), json.dumps(hello_msg("r-hello"))]
        )
        asyncio.run(sidecar._handler(ws))
        payloads = sent_controls(ws)
        self.assertEqual("r-oversized", payloads[0]["request_id"])
        self.assertEqual("hello.ack", payloads[1]["type"])
        self.assertEqual("r-hello", payloads[1]["request_id"])


if __name__ == "__main__":
    unittest.main()
