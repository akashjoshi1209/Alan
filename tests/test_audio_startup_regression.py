"""Regression tests for non-blocking neon startup around the audio sidecar.

These tests use mocks only: no real WebSocket server, no audio devices, no
network listeners.  They pin two lifecycle invariants that were violated when
the neon desktop stopped reaching ``HTTP server listening on 127.0.0.1:8767``:

1. ``WebSocketClient.connect()`` must start its reader thread *before* calling
   ``on_open``.  Otherwise the engine's ``_on_ws_open`` sends the hello frame
   and waits for a reply that no thread can read yet.
2. The engine must send the hello handshake only after ``connect()`` has fully
   returned (and therefore after the reader thread exists).
"""

from __future__ import annotations

import base64
import hashlib
import threading
import unittest
from unittest import mock

from alan.audio_engine import AudioEngine
from alan.audio_ws_client import WebSocketClient

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _HandshakeSocket:
    """Fake socket that completes one WebSocket handshake, then closes."""

    def __init__(self) -> None:
        self.sent = b""
        self._handshaken = False

    def settimeout(self, timeout: float) -> None:
        return None

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, size: int) -> bytes:
        if self._handshaken:
            return b""
        self._handshaken = True
        request = self.sent.decode("ascii", errors="ignore")
        key = None
        for line in request.split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
                break
        assert key is not None, "client never sent Sec-WebSocket-Key"
        accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        return (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")

    def close(self) -> None:
        return None


class TestWebSocketConnectLifecycle(unittest.TestCase):
    def test_reader_thread_exists_when_on_open_runs(self):
        """connect() must start the reader before invoking on_open."""
        observed: dict[str, object] = {}
        client = WebSocketClient("ws://127.0.0.1:8183/")
        holder: dict[str, object] = {"client": client}

        def on_open() -> None:
            c = holder["client"]
            assert isinstance(c, WebSocketClient)
            observed["reader_thread"] = c._reader_thread

        client._on_open = on_open  # type: ignore[assignment]
        holder["client"] = client

        with mock.patch(
            "alan.audio_ws_client.socket.create_connection",
            return_value=_HandshakeSocket(),
        ):
            client.connect()

        self.assertIsNotNone(
            observed.get("reader_thread"),
            "on_open ran before the reader thread existed; hello reply "
            "cannot be read and startup stalls on event.wait(timeout=5.0)",
        )


class TestAudioEngineStartupLifecycle(unittest.TestCase):
    def test_hello_is_sent_only_after_connect_returns(self):
        """The hello handshake must follow a fully established connection."""
        engine = AudioEngine()

        order: list[str] = []

        def client_factory(*args, **kwargs):
            fake = mock.MagicMock()
            fake.is_connected.return_value = True

            def connect() -> None:
                order.append("connect:start")
                # Real WebSocketClient invokes on_open synchronously here.
                kwargs["on_open"]()
                order.append("connect:end")

            fake.connect.side_effect = connect
            return fake

        def send_control(payload, timeout=5.0, *, allow_reconnect=True):
            self.assertFalse(allow_reconnect, "startup handshake must not reconnect recursively")
            order.append("hello")
            self.assertEqual(payload.get("type"), "hello")
            self.assertTrue(payload.get("token"))
            return {
                "type": "hello.ack",
                "status": "ok",
                "protocol_version": 1,
                "client_id": "test-client",
                "request_id": payload["request_id"],
            }

        engine._send_control = mock.Mock(side_effect=send_control)  # type: ignore[method-assign]

        with mock.patch.object(AudioEngine, "_read_auth_token", return_value="test-token"):
            with mock.patch("alan.audio_engine.WebSocketClient", side_effect=client_factory):
                engine.start()
                # start() is lazy: it does not connect. The connection (and the
                # hello handshake) happens on first use via connect() /
                # _ensure_sidecar(). Trigger it explicitly to test the handshake
                # ordering.
                engine.connect()

        self.assertEqual(
            order,
            ["connect:start", "connect:end", "hello"],
            "hello must be sent after connect() returns, when the reader "
            "thread can process the ack",
        )


if __name__ == "__main__":
    unittest.main()
