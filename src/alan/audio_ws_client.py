"""Minimal WebSocket client using only the standard library.

Used by the main Alan process to talk to the Audio I/O sidecar over loopback.
PyAudio and websocket-client are deliberately NOT installed in the main
environment (ADR-003), so this implements just enough of the WebSocket RFC
6455 to exchange JSON control frames and binary PCM frames with the sidecar.

Supports:
  * Client → server: text frames (JSON control), binary frames (PCM)
  * Server → client: text frames (JSON responses), binary frames (PCM)
  * Masking (client-to-server frames are masked per RFC 6455)
  * Ping/pong for keepalive
  * Clean close handshake

Does NOT support: extensions, compression, fragmented messages (assumes all
messages fit in a single frame), payload lengths > 65535 (uses 16-bit length).
"""

from __future__ import annotations

import json
import logging
import socket
import struct
import threading
import time
from typing import Callable, Optional, Sequence

logger = logging.getLogger("audio_ws_client")

OPCODE_TEXT = 0x1
OPCODE_BINARY = 0x2
OPCODE_CLOSE = 0x8
OPCODE_PING = 0x9
OPCODE_PONG = 0xA

STATUS_NORMAL = 1000


class WebSocketError(Exception):
    """Raised on WebSocket protocol errors."""


class WebSocketClient:
    """A minimal WebSocket client over a raw TCP socket.

    Parameters
    ----------
    url:
        ``ws://host:port/path``. Only ``ws://`` is supported (loopback only,
        no TLS).
    on_message:
        Callback invoked with each received message: ``on_message(data, is_binary)``.
    on_open:
        Callback invoked once the handshake completes.
    on_close:
        Callback invoked when the connection closes.
    timeout:
        Socket timeout in seconds for connect and recv.
    headers:
        Additional HTTP handshake header lines, e.g. ``X-Api-Key: ...``.
        Values are validated so a malicious header cannot inject a request.
    """

    def __init__(
        self,
        url: str,
        *,
        on_message: Optional[Callable[[bytes, bool], None]] = None,
        on_open: Optional[Callable[[], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
        timeout: float = 10.0,
        headers: Optional[Sequence[str]] = None,
    ) -> None:
        if not url.startswith("ws://"):
            raise WebSocketError(f"only ws:// URLs supported, got {url!r}")
        self._url = url
        self._on_message = on_message
        self._on_open = on_open
        self._on_close = on_close
        self._timeout = timeout
        self._headers: list[str] = []
        for line in headers or ():
            text = str(line)
            if "\r" in text or "\n" in text or ":" not in text:
                raise WebSocketError("invalid handshake header")
            self._headers.append(text)

        self._rx_buffer = bytearray()
        self._sock: Optional[socket.socket] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        self._connected = threading.Event()

        # Parse URL.
        rest = url[len("ws://") :]
        if "/" in rest:
            self._host, path = rest.split("/", 1)
            self._path = "/" + path
        else:
            self._host = rest
            self._path = "/"
        if ":" in self._host:
            self._host, port_str = self._host.rsplit(":", 1)
            self._port = int(port_str)
        else:
            self._port = 80

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Perform the TCP connect and WebSocket handshake."""
        self._sock = socket.create_connection((self._host, self._port), self._timeout)
        self._sock.settimeout(self._timeout)

        key = self._base64(self._nonce())
        extra = "".join(f"{line}\r\n" for line in self._headers)
        request = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {self._host}:{self._port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"{extra}\r\n"
        )
        self._sock.sendall(request.encode("utf-8"))

        # Read handshake response.
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketError("connection closed during handshake")
            response += chunk

        head, tail = response.split(b"\r\n\r\n", 1)
        # A server may send its first WebSocket frame in the same TCP segment
        # as the upgrade response. Discarding the tail lost that result.
        self._rx_buffer.extend(tail)
        headers = head.decode("utf-8", errors="replace").split("\r\n")
        status_line = headers[0]
        if " 101 " not in status_line:
            raise WebSocketError(f"handshake failed: {status_line}")

        accept = None
        for line in headers[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                accept = line.split(":", 1)[1].strip()
                break
        if accept != self._base64(
            self._sha1(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
        ):
            raise WebSocketError("handshake accept mismatch")

        self._connected.set()

        # Start the reader thread BEFORE invoking on_open.  on_open may send a
        # control frame and wait for its reply (AudioEngine sends "hello"); if
        # no reader exists yet, that wait can only time out and stalls startup.
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

        if self._on_open:
            try:
                self._on_open()
            except Exception:
                logger.exception("on_open callback failed")

    # ------------------------------------------------------------------
    # Framing
    # ------------------------------------------------------------------

    @staticmethod
    def _base64(data: bytes) -> str:
        import base64

        return base64.b64encode(data).decode("ascii")

    def _send_frame(
        self, opcode: int, payload: bytes, *, allow_closed: bool = False
    ) -> None:
        """Send one WebSocket frame (client-to-server, masked)."""
        if not allow_closed and (self._closed.is_set() or self._sock is None):
            raise WebSocketError("connection is closed")

        fin = 0x80
        masked = 0x80  # client-to-server frames are masked
        length = len(payload)

        if length <= 125:
            header = bytes([fin | opcode, masked | length])
        elif length <= 65535:
            header = bytes([fin | opcode, masked | 126]) + struct.pack(">H", length)
        else:
            raise WebSocketError(f"payload too large: {length} bytes")

        mask_key = self._masking_key()
        masked_payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

        with self._send_lock:
            if self._sock is None:
                raise WebSocketError("connection is closed")
            self._sock.sendall(header + mask_key + masked_payload)

    def _read_frame(self) -> tuple[int, bytes]:
        """Read one WebSocket frame from the server."""
        if self._sock is None:
            raise WebSocketError("connection is closed")

        header = self._recv_exact(2)
        if not header:
            raise WebSocketError("connection closed")

        byte1, byte2 = header
        fin = bool(byte1 & 0x80)
        opcode = byte1 & 0x0F
        masked = bool(byte2 & 0x80)
        length = byte2 & 0x7F

        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]

        mask_key = self._recv_exact(4) if masked else b"\x00\x00\x00\x00"
        payload = self._recv_exact(length) if length else b""

        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

        if opcode == OPCODE_CLOSE:
            raise WebSocketError("received close frame")
        if opcode == OPCODE_PING:
            self._send_frame(OPCODE_PONG, payload)
            return opcode, payload

        return opcode, payload

    def _recv_exact(self, n: int) -> bytes:
        """Read exactly ``n`` bytes, retrying harmless receive timeouts.

        The configured socket timeout is used as a polling interval for the
        reader thread.  An ordinary timeout does not mean the connection is
        unhealthy; already received bytes are kept and reception resumes.
        Closing the connection or any real socket failure still terminates the
        read by raising :class:`WebSocketError`.
        """
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            if self._rx_buffer:
                take = min(remaining, len(self._rx_buffer))
                chunks.append(bytes(self._rx_buffer[:take]))
                del self._rx_buffer[:take]
                remaining -= take
                if remaining == 0:
                    break
            if self._closed.is_set() or self._sock is None:
                raise WebSocketError("connection closed")
            sock = self._sock
            if sock is None:
                # close() may clear the socket between the check and the read.
                raise WebSocketError("connection closed")
            try:
                chunk = sock.recv(remaining)
            except socket.timeout:
                if self._closed.is_set() or self._sock is None:
                    raise WebSocketError("connection closed") from None
                continue
            except OSError as exc:
                if self._closed.is_set():
                    raise WebSocketError("connection closed") from None
                raise WebSocketError(f"socket receive failed: {exc}") from exc
            if not chunk:
                raise WebSocketError("connection closed")
            chunks.append(bytes(chunk))
            remaining -= len(chunk)
        return b"".join(chunks)

    @staticmethod
    def _nonce() -> bytes:
        import os

        return os.urandom(16)

    @staticmethod
    def _masking_key() -> bytes:
        """Return the 4-byte RFC 6455 mask for a client-to-server frame."""
        import os

        return os.urandom(4)

    @staticmethod
    def _sha1(data: str | bytes) -> bytes:
        import hashlib

        if isinstance(data, str):
            data = data.encode("utf-8")
        return hashlib.sha1(data).digest()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def send_text(self, text: str) -> None:
        """Send a text frame."""
        self._send_frame(OPCODE_TEXT, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        """Send a binary frame."""
        self._send_frame(OPCODE_BINARY, data)

    def close(self, code: int = STATUS_NORMAL) -> None:
        """Close the WebSocket connection with a proper close handshake.

        The close frame must go out *before* ``_closed`` is set: setting it
        first makes ``_send_frame`` refuse the frame, so peers never received
        one. The socket is also cleared under ``_send_lock`` so a send cannot
        race teardown and hit ``None``.
        """
        if self._closed.is_set():
            return
        try:
            if self._sock is not None:
                try:
                    self._send_frame(
                        OPCODE_CLOSE, struct.pack(">H", code), allow_closed=True
                    )
                except Exception:
                    pass
        finally:
            self._closed.set()
            with self._send_lock:
                sock = self._sock
                self._sock = None
            self._connected.clear()
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        if self._on_close:
            try:
                self._on_close()
            except Exception:
                logger.exception("on_close callback failed")

    def is_connected(self) -> bool:
        return self._connected.is_set() and not self._closed.is_set()

    def _read_loop(self) -> None:
        """Read frames in a background thread and dispatch to callbacks."""
        while not self._closed.is_set():
            try:
                opcode, payload = self._read_frame()
            except (WebSocketError, OSError):
                # OSError can surface when close() races a blocking recv().
                # Treat it like any other WebSocketError so the reader exits
                # through close() instead of raising in a background thread.
                break
            if opcode == OPCODE_CLOSE:
                break
            if opcode not in (OPCODE_TEXT, OPCODE_BINARY):
                # PING was already answered in _read_frame; PONG and any other
                # control frame carries no application payload. Dispatching it
                # would feed a 20s server keepalive into the JSON decoder.
                continue
            if self._on_message:
                try:
                    self._on_message(payload, opcode == OPCODE_BINARY)
                except Exception:
                    logger.exception("on_message callback failed")
        self.close()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()
        return False
