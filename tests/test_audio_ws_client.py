"""Regression tests for the stdlib WebSocket client.

These tests never open a real socket.  Fake sockets capture frames produced by
``WebSocketClient._send_frame()`` so the RFC 6455 mask can be verified directly,
and script receive timeouts so an idle connection is not mistaken for a failure.
"""
from __future__ import annotations

import socket
import struct
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_ws_client import (  # noqa: E402
    OPCODE_BINARY,
    OPCODE_CLOSE,
    OPCODE_PING,
    OPCODE_PONG,
    OPCODE_TEXT,
    WebSocketClient,
    WebSocketError,
)

MASK_KEY = b"\x01\x02\x03\x04"


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    def close(self) -> None:
        self.closed = True


class ScriptedSocket(FakeSocket):
    """Feed scripted recv() results, including socket timeout exceptions."""

    def __init__(self, *results: object) -> None:
        super().__init__()
        self.results = list(results)
        self.recv_calls: list[int] = []
        self.closed = False

    def recv(self, size: int) -> bytes:
        self.recv_calls.append(size)
        if not self.results:
            raise AssertionError("recv called with no scripted result remaining")
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        if len(result) > size:
            raise AssertionError("scripted recv result exceeds requested size")
        return result


class WaitingSocket(FakeSocket):
    """A reader-facing socket that never produces data until closed."""

    error: BaseException | None = None

    def __init__(self) -> None:
        super().__init__()
        self.recv_calls = 0
        self.recv_started = threading.Event()
        self.closed = False

    def recv(self, size: int) -> bytes:
        self.recv_calls += 1
        self.recv_started.set()
        if self.error is not None:
            raise self.error
        raise socket.timeout()


class ErrorSocket(WaitingSocket):
    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error


def make_client() -> tuple[WebSocketClient, FakeSocket]:
    client = WebSocketClient("ws://127.0.0.1:8183/")
    sock = FakeSocket()
    client._sock = sock  # type: ignore[assignment]
    return client, sock


def decode_client_frame(frame: bytes) -> tuple[int, int, bytes, bytes]:
    """Return opcode, declared length, mask key, and decoded payload."""
    first, second = frame[0], frame[1]
    if not second & 0x80:
        raise AssertionError("MASK bit is not set")
    opcode = first & 0x0F
    length = second & 0x7F
    offset = 2
    if length == 126:
        length = struct.unpack(">H", frame[2:4])[0]
        offset = 4
    elif length == 127:
        length = struct.unpack(">Q", frame[2:10])[0]
        offset = 10

    key = frame[offset : offset + 4]
    masked_payload = frame[offset + 4 :]
    payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(masked_payload))
    return opcode, length, key, payload


class TestWebSocketMasking(unittest.TestCase):
    def test_nonce_still_returns_16_random_bytes(self):
        with mock.patch("os.urandom", return_value=b"n" * 16) as urandom:
            self.assertEqual(b"n" * 16, WebSocketClient._nonce())
        urandom.assert_called_once_with(16)

    def test_masking_key_generator_returns_four_random_bytes(self):
        with mock.patch("os.urandom", return_value=MASK_KEY) as urandom:
            key = WebSocketClient._masking_key()
        self.assertEqual(MASK_KEY, key)
        urandom.assert_called_once_with(4)
        self.assertEqual(4, len(WebSocketClient._masking_key()))

    def test_send_frame_uses_masking_key_not_nonce(self):
        client, sock = make_client()
        with mock.patch.object(
            WebSocketClient, "_masking_key", return_value=MASK_KEY
        ) as masking_key, mock.patch.object(
            WebSocketClient,
            "_nonce",
            side_effect=AssertionError("_nonce must not be used as a mask"),
        ) as nonce:
            client._send_frame(OPCODE_TEXT, b"hello")

        masking_key.assert_called_once_with()
        nonce.assert_not_called()
        frame = sock.sent[0]
        self.assertTrue(frame[1] & 0x80)
        self.assertEqual(MASK_KEY, frame[2:6])

    def test_all_client_to_server_frames_set_mask_bit(self):
        cases = (
            (OPCODE_TEXT, b"{}"),
            (OPCODE_BINARY, b"\x00\x01\x02"),
            (OPCODE_PING, b"ping"),
            (OPCODE_CLOSE, struct.pack(">H", 1000)),
        )
        for opcode, payload in cases:
            with self.subTest(opcode=opcode):
                client, sock = make_client()
                with mock.patch.object(
                    WebSocketClient, "_masking_key", return_value=MASK_KEY
                ):
                    client._send_frame(opcode, payload)
                frame = sock.sent[0]
                self.assertTrue(frame[1] & 0x80)

    def test_short_payload_is_masked_with_four_byte_key(self):
        payload = b"hello"
        client, sock = make_client()
        with mock.patch.object(WebSocketClient, "_masking_key", return_value=MASK_KEY):
            client._send_frame(OPCODE_TEXT, payload)

        frame = sock.sent[0]
        self.assertEqual(bytes([0x80 | OPCODE_TEXT, 0x80 | len(payload)]), frame[:2])
        opcode, length, key, decoded = decode_client_frame(frame)
        self.assertEqual(OPCODE_TEXT, opcode)
        self.assertEqual(len(payload), length)
        self.assertEqual(MASK_KEY, key)
        self.assertEqual(payload, decoded)

    def test_extended_payload_length_is_masked_and_decodable(self):
        payload = bytes(range(256)) + bytes(range(44))
        self.assertEqual(300, len(payload))
        client, sock = make_client()
        with mock.patch.object(WebSocketClient, "_masking_key", return_value=MASK_KEY):
            client._send_frame(OPCODE_BINARY, payload)

        frame = sock.sent[0]
        self.assertEqual(0x80 | OPCODE_BINARY, frame[0])
        self.assertEqual(0x80 | 126, frame[1])
        opcode, length, key, decoded = decode_client_frame(frame)
        self.assertEqual(OPCODE_BINARY, opcode)
        self.assertEqual(300, length)
        self.assertEqual(MASK_KEY, key)
        self.assertEqual(payload, decoded)

    def test_public_send_text_and_send_binary_preserve_payload(self):
        text = '{"type":"hello","token":"t"}'
        binary = bytes(range(256))

        client, sock = make_client()
        with mock.patch.object(WebSocketClient, "_masking_key", return_value=MASK_KEY):
            client.send_text(text)
            client.send_binary(binary)

        text_opcode, _, text_key, text_payload = decode_client_frame(sock.sent[0])
        binary_opcode, _, binary_key, binary_payload = decode_client_frame(sock.sent[1])
        self.assertEqual(OPCODE_TEXT, text_opcode)
        self.assertEqual(MASK_KEY, text_key)
        self.assertEqual(text, text_payload.decode("utf-8"))
        self.assertEqual(OPCODE_BINARY, binary_opcode)
        self.assertEqual(MASK_KEY, binary_key)
        self.assertEqual(binary, binary_payload)


class TestWebSocketReceiveTimeouts(unittest.TestCase):
    """A 2-second recv timeout is a poll tick, not a connection failure."""

    def test_recv_exact_retries_timeout_and_keeps_partial_bytes(self):
        client, _ = make_client()
        sock = ScriptedSocket(socket.timeout(), b"ab", socket.timeout(), b"cd")
        client._sock = sock

        self.assertEqual(b"abcd", client._recv_exact(4))
        self.assertEqual([4, 4, 2, 2], sock.recv_calls)
        self.assertFalse(client._closed.is_set())

    def test_timeout_before_header_then_frame_is_received(self):
        client, _ = make_client()
        sock = ScriptedSocket(socket.timeout(), b"\x81\x05", b"hello")
        client._sock = sock

        opcode, payload = client._read_frame()

        self.assertEqual(OPCODE_TEXT, opcode)
        self.assertEqual(b"hello", payload)
        self.assertEqual([2, 2, 5], sock.recv_calls)

    def test_timeout_during_partial_frame_preserves_received_bytes(self):
        client, _ = make_client()
        sock = ScriptedSocket(
            b"\x81",
            socket.timeout(),
            b"\x05",
            b"he",
            socket.timeout(),
            b"llo",
        )
        client._sock = sock

        opcode, payload = client._read_frame()

        self.assertEqual(OPCODE_TEXT, opcode)
        self.assertEqual(b"hello", payload)
        self.assertEqual([2, 1, 1, 5, 3, 3], sock.recv_calls)

    def test_masking_unchanged_when_ping_arrives_after_timeout(self):
        client, _ = make_client()
        sock = ScriptedSocket(socket.timeout(), b"\x89\x04", b"ping")
        client._sock = sock

        with mock.patch.object(WebSocketClient, "_masking_key", return_value=MASK_KEY):
            opcode, payload = client._read_frame()

        self.assertEqual((OPCODE_PING, b"ping"), (opcode, payload))
        self.assertEqual(1, len(sock.sent))
        pong_opcode, length, key, decoded = decode_client_frame(sock.sent[0])
        self.assertEqual(OPCODE_PONG, pong_opcode)
        self.assertEqual(4, length)
        self.assertEqual(MASK_KEY, key)
        self.assertEqual(b"ping", decoded)

    def test_close_while_reader_is_waiting_exits_cleanly(self):
        closed: list[str] = []
        client = WebSocketClient(
            "ws://127.0.0.1:8183/", on_close=lambda: closed.append("closed")
        )
        sock = WaitingSocket()
        client._sock = sock  # type: ignore[assignment]
        client._connected.set()

        with mock.patch("threading.excepthook") as excepthook:
            thread = threading.Thread(target=client._read_loop, daemon=True)
            thread.start()
            self.assertTrue(sock.recv_started.wait(1.0))
            client.close()
            thread.join(1.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(["closed"], closed)
        excepthook.assert_not_called()
        self.assertTrue(sock.closed)
        self.assertFalse(client.is_connected())

    def test_unexpected_socket_error_still_terminates_reader_cleanly(self):
        closed: list[str] = []
        client = WebSocketClient(
            "ws://127.0.0.1:8183/", on_close=lambda: closed.append("closed")
        )
        sock = ErrorSocket(ConnectionResetError("connection reset by peer"))
        client._sock = sock  # type: ignore[assignment]
        client._connected.set()

        with mock.patch("threading.excepthook") as excepthook:
            thread = threading.Thread(target=client._read_loop, daemon=True)
            thread.start()
            thread.join(1.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(["closed"], closed)
        excepthook.assert_not_called()
        self.assertFalse(client.is_connected())

    def test_unexpected_oserror_is_reported_as_websocket_error(self):
        client, _ = make_client()
        sock = ScriptedSocket(ConnectionResetError("connection reset by peer"))
        client._sock = sock

        with self.assertRaisesRegex(WebSocketError, "socket receive failed"):
            client._recv_exact(2)

    def test_empty_recv_removes_a_genuine_connection_failure(self):
        closed: list[str] = []
        client = WebSocketClient(
            "ws://127.0.0.1:8183/", on_close=lambda: closed.append("closed")
        )
        client._sock = ScriptedSocket(b"")  # type: ignore[assignment]
        client._connected.set()

        client._read_loop()

        self.assertEqual(["closed"], closed)
        self.assertFalse(client.is_connected())

    def test_close_frame_still_invokes_close_callback(self):
        closed: list[str] = []
        client = WebSocketClient(
            "ws://127.0.0.1:8183/", on_close=lambda: closed.append("closed")
        )
        client._sock = ScriptedSocket(b"\x88\x00")  # type: ignore[assignment]
        client._connected.set()

        client._read_loop()

        self.assertEqual(["closed"], closed)
        self.assertFalse(client.is_connected())

    def test_ping_keepalive_is_answered_but_not_dispatched(self):
        # The server pings every 20s. The reader answered the ping before this
        # fix, but still handed the empty/control payload to on_message, which
        # tried to JSON-decode it and logged "received invalid JSON".
        messages: list[tuple[bytes, bool]] = []
        closed: list[str] = []
        client = WebSocketClient(
            "ws://127.0.0.1:8183/",
            on_message=lambda data, is_binary: messages.append((data, is_binary)),
            on_close=lambda: closed.append("closed"),
        )
        sock = ScriptedSocket(b"\x89\x02", b"hi", b"")
        client._sock = sock  # type: ignore[assignment]
        client._connected.set()

        client._read_loop()

        self.assertEqual([], messages)
        self.assertEqual(["closed"], closed)
        self.assertGreaterEqual(len(sock.sent), 1)
        pong_opcode, _, _, decoded = decode_client_frame(sock.sent[0])
        self.assertEqual(OPCODE_PONG, pong_opcode)
        self.assertEqual(b"hi", decoded)

    def test_text_and_binary_frames_are_dispatched(self):
        messages: list[tuple[bytes, bool]] = []
        client = WebSocketClient(
            "ws://127.0.0.1:8183/",
            on_message=lambda data, is_binary: messages.append((data, is_binary)),
        )
        # One text frame then one binary frame, then a closed connection.
        sock = ScriptedSocket(b"\x81\x02", b"{}", b"\x82\x02", b"\x00\x01", b"")
        client._sock = sock  # type: ignore[assignment]
        client._connected.set()

        client._read_loop()

        self.assertEqual([(b"{}", False), (b"\x00\x01", True)], messages)


if __name__ == "__main__":
    unittest.main()
