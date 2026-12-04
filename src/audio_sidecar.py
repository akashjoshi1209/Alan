r"""Alan Audio I/O sidecar.

Owns all physical audio devices: microphone input and speaker output via
PyAudio/PortAudio. Runs in its own embeddable Python environment
(env\audio\python) so PyAudio never enters the main .venv (ADR-003).

The main Alan process talks to this sidecar over a loopback WebSocket on
port 8183. Only this process may open physical audio streams.

Protocol (JSON control frames + binary PCM frames):

Every control request carries a ``request_id``. Every *response* (including
errors) echoes it. Unsolicited events carry no ``request_id``. Every control
request, including ``hello``, carries the local auth token.

Client -> sidecar (control):
  {"type":"hello","protocol_version":1,"token":"...","request_id":"..."}
  {"type":"capture.start","token":"...","request_id":"...","device_index":8,
   "sample_rate":16000,"channels":1,"frames_per_buffer":1024}
  {"type":"capture.stop","token":"...","request_id":"..."}
  {"type":"playback.start","token":"...","request_id":"...",
   "sample_rate":16000,"channels":1,"frames_per_buffer":1024}
  {"type":"playback.stop","token":"...","request_id":"..."}
  {"type":"shutdown","token":"...","request_id":"..."}

Sidecar -> client (control, correlated responses):
  {"type":"hello.ack","protocol_version":1,"status":"ok",
   "sidecar_id":"...","client_id":"...","request_id":"..."}
  {"type":"capture.started","device_index":8,"session_id":"...","request_id":"..."}
  {"type":"capture.stopped","session_id":"...","request_id":"..."}
  {"type":"playback.started","session_id":"...","started_monotonic":0.0,
   "request_id":"..."}
  {"type":"playback.stopped","session_id":"...","request_id":"..."}
  {"type":"shutdown.ack","request_id":"..."}
  {"type":"error","code":"...","message":"...","request_id":"..."}

Sidecar -> client (control, unsolicited events — no request_id):
  {"type":"playback.done","playback_id":"..."}
  {"type":"playback.progress","session_id":"...","frames_consumed":12,
   "frames_delta":1,"started_monotonic":0.0}

Binary frames:
  client -> sidecar: playback PCM (raw int16). Accepted only from an
  authenticated connection whose client owns the active playback session.
  sidecar -> client: captured PCM (raw int16, 1024 samples/frame at 16 kHz),
  sent only to the client that owns the active capture session.

The sidecar is a singleton: only one instance may own the physical devices.
A second instance refuses to bind and exits.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Optional

try:
    import websockets
except ImportError as exc:  # pragma: no cover - environment problem
    raise SystemExit(f"websockets is required in the audio sidecar: {exc}")

try:
    import pyaudio  # noqa: PLC0415 -- PyAudio lives in the sidecar interpreter
except ImportError as exc:  # pragma: no cover - environment problem
    raise SystemExit(f"PyAudio is required in the audio sidecar: {exc}")

logger = logging.getLogger("audio_sidecar")

PROTOCOL_VERSION = 1
PORT = int(os.environ.get("AUDIO_PORT", "8183"))
HOST = os.environ.get("AUDIO_HOST", "127.0.0.1")

#: Capture format.
SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # int16
FRAMES_PER_BUFFER = 1024  # 64 ms at 16 kHz

#: Token file path for local authentication.  The sidecar writes a random
#: token here at startup; the main process reads it and presents it in the
#: ``hello`` frame.  This prevents unauthorized local processes from opening
#: the microphone or speaker.
TOKEN_FILE = Path(os.environ.get("ALAN_HOME", os.getcwd())) / "data" / "audio-sidecar.token"

#: Maximum WebSocket message size (1 MB) to prevent memory exhaustion.
MAX_MESSAGE_SIZE = 1_048_576

#: Bounded capture buffer (seconds of audio).
CAPTURE_BUFFER_SECONDS = 2.0
#: Bounded playback buffer (seconds of audio).
PLAYBACK_BUFFER_SECONDS = 2.0


class SidecarAlreadyRunning(Exception):
    """Another audio sidecar instance already owns the devices."""


_REQUEST_ID_RE = re.compile(r'"request_id"\s*:\s*"([^"\\]{1,64})"')


def _extract_request_id(text: str) -> Optional[str]:
    """Recover a request id from malformed JSON when possible.

    A corrupt frame may still contain a well-formed ``request_id`` field.  We
    echo it so the caller's pending request can be completed instead of timing
    out.  Otherwise no id is attached.
    """
    match = _REQUEST_ID_RE.search(text[:MAX_MESSAGE_SIZE])
    return match.group(1) if match else None


class AudioSidecar:
    """Owns physical microphone input and speaker output via PyAudio.

    Runs a WebSocket server on loopback for control + PCM transport from the
    main Alan process. Only one instance may exist at a time.
    """

    def __init__(self) -> None:
        self.sidecar_id = uuid.uuid4().hex[:12]
        self._pa: Optional[pyaudio.PyAudio] = None
        self._input_stream: Optional[pyaudio.Stream] = None
        self._output_stream: Optional[pyaudio.Stream] = None

        # Session ownership.
        self._capture_session_id: Optional[str] = None
        self._playback_session_id: Optional[str] = None

        # Local authentication token.  Written to TOKEN_FILE at startup and
        # presented by clients in the ``hello`` frame.  None until set.
        self._auth_token: Optional[str] = None

        # Bounded capture buffer (callback -> client).  All access to the
        # buffer and its counters is guarded by _capture_condition so stop,
        # retrieval, and stats cannot observe partial updates.
        self._capture_buffer: deque[bytes] = deque()
        self._capture_buffer_max_frames = int(
            CAPTURE_BUFFER_SECONDS * SAMPLE_RATE / FRAMES_PER_BUFFER
        )
        self._capture_frames_dropped = 0
        self._capture_frames_sent = 0
        self._capture_condition = threading.Condition()

        # Bounded playback buffer (client -> callback).
        self._playback_buffer: deque[bytes] = deque()
        self._playback_buffer_lock = threading.Lock()
        self._playback_buffer_max_bytes = int(
            PLAYBACK_BUFFER_SECONDS * SAMPLE_WIDTH * CHANNELS * SAMPLE_RATE
        )
        self._playback_buffer_bytes = 0
        self._playback_frames_dropped = 0
        self._playback_frames_consumed = 0
        self._playback_frames_reported = 0
        self._playback_start_monotonic: Optional[float] = None
        self._playback_condition = threading.Condition()

        # Timing for drift measurement.
        self._input_callback_times: deque[float] = deque(maxlen=1000)
        self._output_callback_times: deque[float] = deque(maxlen=1000)
        self._timing_lock = threading.Lock()

        # Lifecycle.
        self._running = False
        self._capture_stop = threading.Event()
        self._playback_stop = threading.Event()
        self._capture_thread: Optional[threading.Thread] = None
        self._playback_thread: Optional[threading.Thread] = None

        # WebSocket server.
        self._server: Optional[asyncio.AbstractServer] = None
        self._clients: dict[str, object] = {}  # client_id -> WebSocketServerProtocol
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ------------------------------------------------------------------
    # Device management
    # ------------------------------------------------------------------

    def start_pyaudio(self) -> None:
        """Initialise PyAudio."""
        if self._pa is not None:
            return
        self._pa = pyaudio.PyAudio()
        logger.info("PyAudio initialised (sidecar %s)", self.sidecar_id)

    def stop_pyaudio(self) -> None:
        """Terminate PyAudio and close all streams."""
        self.stop_capture()
        self.stop_playback()
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
        logger.info("PyAudio terminated (sidecar %s)", self.sidecar_id)

    def enumerate_devices(self) -> dict:
        """Return input/output device info for diagnostics."""
        if self._pa is None:
            self.start_pyaudio()
        assert self._pa is not None
        inputs = []
        outputs = []
        for i in range(self._pa.get_device_count()):
            info = self._pa.get_device_info_by_index(i)
            entry = {
                "index": i,
                "name": info["name"],
                "host_api": info["hostApi"],
                "max_input_channels": info["maxInputChannels"],
                "max_output_channels": info["maxOutputChannels"],
                "default_sample_rate": info["defaultSampleRate"],
            }
            if info["maxInputChannels"] > 0:
                inputs.append(entry)
            if info["maxOutputChannels"] > 0:
                outputs.append(entry)
        return {
            "sidecar_id": self.sidecar_id,
            "sample_rate": SAMPLE_RATE,
            "channels": CHANNELS,
            "sample_width": SAMPLE_WIDTH,
            "frames_per_buffer": FRAMES_PER_BUFFER,
            "input_devices": inputs,
            "output_devices": outputs,
            "default_input": self._pa.get_default_input_device_info(),
            "default_output": self._pa.get_default_output_device_info(),
        }

    # ------------------------------------------------------------------
    # Microphone capture
    # ------------------------------------------------------------------

    def start_capture(
        self,
        client_id: str,
        device_index: Optional[int] = None,
        sample_rate: int = SAMPLE_RATE,
        channels: int = CHANNELS,
        frames_per_buffer: int = FRAMES_PER_BUFFER,
    ) -> str:
        """Start microphone capture owned by *client_id*.

        Returns a session id. Only one capture session may be active at a time.
        """
        if self._capture_session_id is not None:
            raise SidecarAlreadyRunning(
                f"capture already owned by session {self._capture_session_id}"
            )

        self.start_pyaudio()
        assert self._pa is not None

        def _callback(in_data, frame_count, time_info, status):
            import pyaudio as _pa  # local alias

            adc_time = time_info.get("input_buffer_adc_time")
            capture_time = adc_time if adc_time is not None else time.monotonic()
            with self._timing_lock:
                self._input_callback_times.append(capture_time)

            frame = bytes(in_data)
            with self._capture_condition:
                if len(self._capture_buffer) >= self._capture_buffer_max_frames:
                    self._capture_buffer.popleft()
                    self._capture_frames_dropped += 1
                self._capture_buffer.append(frame)
                self._capture_frames_sent += 1
                self._capture_condition.notify_all()
            return (b"\x00" * frame_count * 2, _pa.paContinue)

        try:
            stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=sample_rate,
                input=True,
                input_device_index=device_index,
                frames_per_buffer=frames_per_buffer,
                stream_callback=_callback,
            )
        except Exception as exc:
            logger.exception("failed to open microphone stream")
            raise

        self._input_stream = stream
        self._capture_session_id = client_id
        self._capture_stop.clear()
        self._capture_thread = threading.Thread(
            target=self._capture_drain_loop, daemon=True
        )
        self._capture_thread.start()
        logger.info(
            "capture started session=%s device=%s rate=%s ch=%s",
            client_id, device_index, sample_rate, channels,
        )
        return client_id

    def _capture_drain_loop(self) -> None:
        """Wake clients waiting on capture frames.

        Runs while capture is active. Clients pull frames via the WebSocket
        handler; this loop just keeps the condition variable alive so waits
        can be interrupted on stop.
        """
        while not self._capture_stop.is_set():
            with self._capture_condition:
                self._capture_condition.wait(timeout=0.05)

    def stop_capture(self) -> None:
        """Stop microphone capture and release the session."""
        self._capture_stop.set()
        with self._capture_condition:
            self._capture_condition.notify_all()
        thread = self._capture_thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._capture_thread = None
        if self._input_stream is not None:
            try:
                self._input_stream.stop_stream()
                self._input_stream.close()
            except Exception:
                pass
            self._input_stream = None
        old_session = self._capture_session_id
        with self._capture_condition:
            self._capture_session_id = None
            # Clear stale frames and counters under the same condition used by
            # the callback and get_capture_frame() to avoid mixed-state reads.
            self._capture_buffer.clear()
            self._capture_frames_dropped = 0
            self._capture_frames_sent = 0
            self._capture_condition.notify_all()
        if old_session is not None:
            logger.info("capture stopped session=%s", old_session)

    def get_capture_frame(self, timeout: float = 0.05) -> Optional[bytes]:
        """Pop one captured PCM frame for the client WebSocket handler."""
        deadline = time.monotonic() + timeout
        with self._capture_condition:
            while not self._capture_buffer:
                if self._capture_stop.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._capture_condition.wait(timeout=remaining)
            return self._capture_buffer.popleft()

    def capture_stats(self) -> dict:
        with self._capture_condition:
            return {
                "session_id": self._capture_session_id,
                "frames_sent": self._capture_frames_sent,
                "frames_dropped": self._capture_frames_dropped,
                "buffer_frames": len(self._capture_buffer),
                "active": self._input_stream is not None,
            }

    # ------------------------------------------------------------------
    # Speaker playback
    # ------------------------------------------------------------------

    def start_playback(
        self,
        client_id: str,
        sample_rate: int = SAMPLE_RATE,
        channels: int = CHANNELS,
        frames_per_buffer: int = FRAMES_PER_BUFFER,
        output_device_index: Optional[int] = None,
    ) -> str:
        """Start speaker playback owned by *client_id*.

        Returns a session id. Only one playback session may be active at a
        time.  When *output_device_index* is None, the Windows default output
        device is used.
        """
        if self._playback_session_id is not None:
            raise SidecarAlreadyRunning(
                f"playback already owned by session {self._playback_session_id}"
            )

        self.start_pyaudio()
        assert self._pa is not None
        with self._playback_buffer_lock:
            # The byte budget is two *seconds* of audio, not a fixed byte count
            # borrowed from the 16 kHz capture rate.  At Piper's 22.05 kHz the
            # same limit in bytes would drop a chunk of every long reply.
            self._playback_buffer_max_bytes = int(
                PLAYBACK_BUFFER_SECONDS * SAMPLE_WIDTH * channels * sample_rate
            )
            # A new utterance gets a fresh audible timeline; counters from a
            # previous session must not leak into AEC position estimates.
            self._playback_frames_consumed = 0
            self._playback_frames_reported = 0
            self._playback_start_monotonic = time.monotonic()

        def _callback(in_data, frame_count, time_info, status):
            import pyaudio as _pa  # local alias

            dac_time = time_info.get("output_buffer_dac_time")
            play_time = dac_time if dac_time is not None else time.monotonic()
            with self._timing_lock:
                self._output_callback_times.append(play_time)

            frame_bytes = frame_count * SAMPLE_WIDTH * channels
            consumed = 0
            with self._playback_buffer_lock:
                if self._playback_buffer:
                    chunk = self._playback_buffer.popleft()
                    self._playback_buffer_bytes -= len(chunk)
                    self._playback_frames_consumed += 1
                    consumed = self._playback_frames_consumed
                    # Pad or truncate.
                    if len(chunk) < frame_bytes:
                        chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
                    elif len(chunk) > frame_bytes:
                        chunk = chunk[:frame_bytes]
                else:
                    chunk = b"\x00" * frame_bytes
            if consumed:
                self._emit_playback_progress(self._playback_session_id, consumed)
            return (chunk, _pa.paContinue)

        try:
            stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=sample_rate,
                output=True,
                output_device_index=output_device_index,
                frames_per_buffer=frames_per_buffer,
                stream_callback=_callback,
            )
        except Exception as exc:
            logger.exception("failed to open speaker stream")
            raise

        self._output_stream = stream
        self._playback_session_id = client_id
        self._playback_stop.clear()
        self._playback_thread = threading.Thread(
            target=self._playback_drain_loop, daemon=True
        )
        self._playback_thread.start()
        logger.info(
            "playback started session=%s rate=%s ch=%s",
            client_id, sample_rate, channels,
        )
        return client_id

    def _playback_drain_loop(self) -> None:
        """Keep the playback condition alive while the stream runs."""
        while not self._playback_stop.is_set():
            with self._playback_condition:
                self._playback_condition.wait(timeout=0.05)

    def submit_playback_pcm(self, data: bytes) -> None:
        """Submit PCM bytes to the playback buffer for the output callback."""
        with self._playback_buffer_lock:
            # Enforce bounded buffer: drop oldest if full.
            while (
                self._playback_buffer_bytes + len(data)
                > self._playback_buffer_max_bytes
                and self._playback_buffer
            ):
                old = self._playback_buffer.popleft()
                self._playback_buffer_bytes -= len(old)
                self._playback_frames_dropped += 1
            self._playback_buffer.append(data)
            self._playback_buffer_bytes += len(data)
        with self._playback_condition:
            self._playback_condition.notify_all()

    def stop_playback(self) -> None:
        """Stop speaker playback and release the session."""
        self._playback_stop.set()
        with self._playback_condition:
            self._playback_condition.notify_all()
        thread = self._playback_thread
        if thread is not None:
            thread.join(timeout=2.0)
            self._playback_thread = None
        if self._output_stream is not None:
            try:
                self._output_stream.stop_stream()
                self._output_stream.close()
            except Exception:
                pass
            self._output_stream = None
        old_session = self._playback_session_id
        self._playback_session_id = None
        with self._playback_buffer_lock:
            self._playback_buffer.clear()
            self._playback_buffer_bytes = 0
        if old_session is not None:
            logger.info("playback stopped session=%s", old_session)

    def playback_stats(self) -> dict:
        with self._playback_buffer_lock:
            return {
                "session_id": self._playback_session_id,
                "frames_consumed": self._playback_frames_consumed,
                "frames_dropped": self._playback_frames_dropped,
                "buffer_bytes": self._playback_buffer_bytes,
                "active": self._output_stream is not None,
            }

    def _emit_playback_progress(self, session_id: Optional[str], consumed: int) -> None:
        """Tell the owning client how many frames the speaker actually played.

        The PyAudio callback runs off the asyncio loop, so the JSON frame is
        scheduled back onto that loop.  Only the delta since the last event is
        sent; the engine keeps its own cumulative position.
        """
        loop = self._loop
        websocket = self._clients.get(session_id) if session_id else None
        if loop is None or websocket is None:
            return
        with self._playback_buffer_lock:
            delta = consumed - self._playback_frames_reported
            started = self._playback_start_monotonic
            if delta <= 0:
                return
            self._playback_frames_reported = consumed
        try:
            asyncio.run_coroutine_threadsafe(
                self._send(websocket, {
                    "type": "playback.progress",
                    "session_id": session_id,
                    "frames_consumed": consumed,
                    "frames_delta": delta,
                    "started_monotonic": started,
                }),
                loop,
            )
        except Exception:
            # A progress event is advisory; never let it disturb playback.
            pass

    # ------------------------------------------------------------------
    # Timing / drift
    # ------------------------------------------------------------------

    def timing_stats(self) -> dict:
        with self._timing_lock:
            input_times = list(self._input_callback_times)
            output_times = list(self._output_callback_times)
        if len(input_times) < 2 or len(output_times) < 2:
            return {"reliable": False}
        input_span = input_times[-1] - input_times[0]
        output_span = output_times[-1] - output_times[0]
        if input_span <= 0 or output_span <= 0:
            return {"reliable": False}
        input_rate = (len(input_times) - 1) / input_span
        output_rate = (len(output_times) - 1) / output_span
        drift_ppm = (input_rate - output_rate) / output_rate * 1e6
        return {
            "input_count": len(input_times),
            "output_count": len(output_times),
            "input_span_s": input_span,
            "output_span_s": output_span,
            "input_rate_hz": input_rate,
            "output_rate_hz": output_rate,
            "drift_ppm": drift_ppm,
            "drift_ms_per_s": drift_ppm / 1000.0,
            "reliable": len(input_times) > 10 and len(output_times) > 10,
        }

    # ------------------------------------------------------------------
    # WebSocket server
    # ------------------------------------------------------------------

    async def _handler(self, websocket) -> None:
        """Handle one client WebSocket connection.

        ``hello`` establishes exactly one authenticated identity for the
        connection.  That identity is stored in *context* and is the only
        identity allowed to own capture/playback sessions.  It is propagated
        back here explicitly on disconnect for deterministic cleanup.
        """
        context: dict[str, object] = {
            "client_id": None,
            "authenticated": False,
            "capture_task": None,
        }
        try:
            async for message in websocket:
                if isinstance(message, str):
                    if len(message) > MAX_MESSAGE_SIZE:
                        error = {
                            "type": "error",
                            "code": "message_too_large",
                            "message": "control frame exceeds maximum size",
                        }
                        request_id = _extract_request_id(message)
                        if request_id is not None:
                            error["request_id"] = request_id
                        await self._send(websocket, error)
                        continue
                    await self._control_message(websocket, message, context)
                else:
                    if len(message) > MAX_MESSAGE_SIZE:
                        await self._send(websocket, {
                            "type": "error",
                            "code": "message_too_large",
                            "message": "PCM frame exceeds maximum size",
                        })
                        continue
                    # Binary PCM frame from client (playback data).
                    await self._pcm_message(websocket, message, context)
        except Exception:
            logger.exception("client connection error")
        finally:
            task = context.get("capture_task")
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("capture forward task failed")
            client_id = context.get("client_id")
            if isinstance(client_id, str) and client_id:
                await self._release_client(client_id)

    def _token_valid(self, token: object) -> bool:
        """Constant-time comparison of a client token with the sidecar token."""
        return (
            isinstance(token, str)
            and bool(token)
            and isinstance(self._auth_token, str)
            and bool(self._auth_token)
            and secrets.compare_digest(token, self._auth_token)
        )

    async def _control_message(
        self, websocket, text: str, context: dict[str, object]
    ) -> None:
        """Handle one authenticated control frame and correlate its response."""
        try:
            msg = json.loads(text)
        except ValueError:
            await self._send_error(websocket, text, None, "bad_json", "invalid JSON")
            return
        if not isinstance(msg, dict):
            await self._send_error(websocket, text, None, "bad_json", "control frame must be an object")
            return

        mtype = msg.get("type")

        # Every control frame, hello included, must carry the local token.
        if not self._token_valid(msg.get("token")):
            await self._send_error(
                websocket, text, msg, "unauthorized", "invalid or missing token"
            )
            return

        if mtype == "hello":
            if context.get("authenticated"):
                await self._send_error(
                    websocket, text, msg, "already_authenticated",
                    "connection identity is already established",
                )
                return
            if msg.get("protocol_version") != PROTOCOL_VERSION:
                await self._send_error(
                    websocket, text, msg, "protocol_mismatch",
                    f"unsupported protocol version {msg.get('protocol_version')!r}",
                )
                return
            # A fresh identity is assigned for every connection so a reconnect
            # can never inherit the previous connection's physical sessions.
            client_id = uuid.uuid4().hex[:12]
            while client_id in self._clients:
                client_id = uuid.uuid4().hex[:12]
            context["client_id"] = client_id
            context["authenticated"] = True
            self._clients[client_id] = websocket
            await self._respond(websocket, msg, {
                "type": "hello.ack",
                "protocol_version": PROTOCOL_VERSION,
                "status": "ok",
                "sidecar_id": self.sidecar_id,
                "client_id": client_id,
            })
            return

        if not context.get("authenticated") or not context.get("client_id"):
            await self._send_error(
                websocket, text, msg, "unauthorized", "hello handshake required"
            )
            return

        # The authenticated connection identity owns physical sessions.  Any
        # client_id in the control frame is deliberately ignored.
        client_id = str(context["client_id"])

        if mtype == "capture.start":
            try:
                sid = self.start_capture(
                    client_id=client_id,
                    device_index=msg.get("device_index"),
                    sample_rate=msg.get("sample_rate", SAMPLE_RATE),
                    channels=msg.get("channels", CHANNELS),
                    frames_per_buffer=msg.get("frames_per_buffer", FRAMES_PER_BUFFER),
                )
            except SidecarAlreadyRunning as exc:
                await self._send_error(websocket, text, msg, "capture_busy", str(exc))
                return
            except Exception as exc:
                logger.exception("capture.start failed")
                await self._send_error(websocket, text, msg, "capture_failed", str(exc))
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None  # direct synchronous test call
            if loop is not None:
                context["capture_task"] = loop.create_task(
                    self._capture_forward_loop(websocket, client_id)
                )
            await self._respond(websocket, msg, {
                "type": "capture.started",
                "session_id": sid,
                "device_index": msg.get("device_index"),
            })
        elif mtype == "capture.stop":
            if self._capture_session_id != client_id:
                await self._send_error(
                    websocket, text, msg, "not_owner",
                    "capture session is not owned by this connection",
                )
                return
            self.stop_capture()
            task = context.get("capture_task")
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
            context["capture_task"] = None
            await self._respond(websocket, msg, {
                "type": "capture.stopped", "session_id": client_id,
            })
        elif mtype == "playback.start":
            output_device_index = msg.get("output_device_index")
            try:
                sid = self.start_playback(
                    client_id=client_id,
                    sample_rate=msg.get("sample_rate", SAMPLE_RATE),
                    channels=msg.get("channels", CHANNELS),
                    frames_per_buffer=msg.get("frames_per_buffer", FRAMES_PER_BUFFER),
                    output_device_index=output_device_index,
                )
            except SidecarAlreadyRunning as exc:
                await self._send_error(websocket, text, msg, "playback_busy", str(exc))
                return
            except Exception as exc:
                logger.exception("playback.start failed")
                await self._send_error(websocket, text, msg, "playback_failed", str(exc))
                return
            await self._respond(websocket, msg, {
                "type": "playback.started",
                "session_id": sid,
                "started_monotonic": self._playback_start_monotonic,
                "output_device_index": output_device_index,
            })
        elif mtype == "devices.enumerate":
            try:
                dev_info = self.enumerate_devices()
                await self._respond(websocket, msg, {
                    "type": "devices.enumerated",
                    "input_devices": dev_info["input_devices"],
                    "output_devices": dev_info["output_devices"],
                    "default_input": dev_info["default_input"],
                    "default_output": dev_info["default_output"],
                })
            except Exception as exc:
                logger.exception("devices.enumerate failed")
                await self._send_error(websocket, text, msg, "device_enumeration_failed", str(exc))
        elif mtype == "playback.stop":
            if self._playback_session_id != client_id:
                await self._send_error(
                    websocket, text, msg, "not_owner",
                    "playback session is not owned by this connection",
                )
                return
            self.stop_playback()
            await self._respond(websocket, msg, {
                "type": "playback.stopped", "session_id": client_id,
            })
        elif mtype == "shutdown":
            await self._respond(websocket, msg, {"type": "shutdown.ack"})
            asyncio.get_event_loop().call_later(0.5, self._shutdown)
        else:
            await self._send_error(
                websocket, text, msg, "unknown_control",
                f"unknown control type {mtype!r}",
            )

    async def _capture_forward_loop(self, websocket, client_id: str) -> None:
        """Stream captured PCM to the client that owns the capture session."""
        try:
            while self._capture_session_id == client_id:
                frame = self.get_capture_frame(timeout=0)
                if frame is None:
                    await asyncio.sleep(0.01)
                    continue
                await websocket.send(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("capture frame forwarding failed")

    async def _pcm_message(
        self, websocket, data: bytes, context: dict[str, object]
    ) -> None:
        """Client submits PCM for playback.

        Rejects frames from unauthenticated connections and from any client
        that does not own the active playback session.
        """
        if not context.get("authenticated") or not context.get("client_id"):
            await self._send(websocket, {
                "type": "error", "code": "unauthorized",
                "message": "binary PCM requires an authenticated connection",
            })
            return
        client_id = str(context["client_id"])
        if self._playback_session_id != client_id:
            await self._send(websocket, {
                "type": "error", "code": "no_playback_session",
                "message": "no playback session owned by this connection",
            })
            return
        self.submit_playback_pcm(data)

    async def _respond(self, websocket, msg: dict, payload: dict) -> None:
        """Send a correlated response for a parsed control request."""
        await self._send(websocket, payload, msg.get("request_id"))

    async def _send_error(
        self,
        websocket,
        text: Optional[str],
        msg: Optional[dict],
        code: str,
        message: str,
    ) -> None:
        """Send an error response, preserving the request id when available."""
        request_id = msg.get("request_id") if isinstance(msg, dict) else None
        if not request_id and text is not None:
            request_id = _extract_request_id(text)
        await self._send(websocket, {
            "type": "error", "code": code, "message": message,
        }, request_id)

    async def _send(
        self, websocket, payload: dict, request_id: Optional[str] = None
    ) -> None:
        """Send one JSON frame, echoing *request_id* when supplied."""
        if request_id is not None:
            payload = dict(payload)
            payload["request_id"] = request_id
        await websocket.send(json.dumps(payload))

    async def _release_client(self, client_id: str) -> None:
        """Release any sessions owned by a disconnected client."""
        if self._capture_session_id == client_id:
            self.stop_capture()
        if self._playback_session_id == client_id:
            self.stop_playback()
        self._clients.pop(client_id, None)

    def _shutdown(self) -> None:
        """Shutdown the WebSocket server from within the event loop."""
        self.stop_capture()
        self.stop_playback()
        self.stop_pyaudio()
        if self._server is not None:
            self._server.close()

    async def run(self) -> None:
        """Run the WebSocket server forever."""
        self._running = True
        self._loop = asyncio.get_running_loop()
        self._server = await websockets.serve(self._handler, HOST, PORT)
        logger.info(
            "audio sidecar listening on %s:%s (sidecar %s)", HOST, PORT, self.sidecar_id
        )
        try:
            await self._server.wait_closed()
        finally:
            self._running = False
            self.stop_capture()
            self.stop_playback()
            self.stop_pyaudio()

    def status(self) -> dict:
        return {
            "sidecar_id": self.sidecar_id,
            "host": HOST,
            "port": PORT,
            "protocol_version": PROTOCOL_VERSION,
            "running": self._running,
            "capture": self.capture_stats(),
            "playback": self.playback_stats(),
            "timing": self.timing_stats(),
        }


def main() -> None:
    """Entry point for the audio sidecar process."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    sidecar = AudioSidecar()

    # Generate a random authentication token and persist it so the main
    # process can present it in the ``hello`` frame.  This prevents
    # unauthorized local processes from opening the microphone or speaker.
    # Fail closed: without a token the server must not start at all.
    try:
        token = secrets.token_urlsafe(32)
        if not token or any(ch.isspace() for ch in token):
            raise RuntimeError("generated token is invalid")
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(token, encoding="utf-8")
        sidecar._auth_token = token
    except Exception as exc:  # pragma: no cover - filesystem issues
        raise SystemExit(f"could not initialise audio sidecar auth token: {exc}")

    try:
        asyncio.run(sidecar.run())
    except KeyboardInterrupt:
        pass
    finally:
        sidecar.stop_capture()
        sidecar.stop_playback()
        sidecar.stop_pyaudio()
        # Best-effort cleanup of the token file.
        try:
            TOKEN_FILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
