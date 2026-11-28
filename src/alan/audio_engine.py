"""AudioEngine — logical audio session and coordination layer.

The main-process AudioEngine no longer owns physical PyAudio devices.  Instead
it connects to the dedicated Audio I/O sidecar (``env/audio/python``) over a
loopback WebSocket (port 8183) and manages logical microphone/TTS sessions on
behalf of callers (Neon desktop, CLI).

Physical device ownership lives entirely in the audio sidecar, which is a
singleton process.  This preserves ADR-003: PyAudio and PortAudio never enter
the main .venv.

Supports two operating modes:

* ``EXCLUSIVE`` (default): microphone and TTS cannot operate simultaneously.
  Preserves the existing push-to-talk behaviour.
* ``FULL_DUPLEX``: microphone capture and TTS playback may operate
  simultaneously, intended for a future verified acoustic echo cancellation
  (AEC) pipeline.  Not enabled by default.

All public methods are thread-safe.  The internal lock is held only for state
checks and mutations — never while waiting on the WebSocket sidecar.
"""

from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .audio_coordinator import AudioCoordinator
from .audio_ws_client import WebSocketClient, WebSocketError

logger = logging.getLogger("alan.audio_engine")

PROTOCOL_VERSION = 1
AUDIO_SIDECAR_PORT = int(os.environ.get("AUDIO_PORT", "8183"))
AUDIO_SIDECAR_HOST = os.environ.get("AUDIO_HOST", "127.0.0.1")

#: Audio format.  Capture is 16 kHz for Whisper; Piper synthesises at 22.05 kHz.
#: Keeping the speaker at Piper's native rate preserves the upper speech band
#: instead of band-limiting every reply to the old-telephone 8 kHz ceiling.
SAMPLE_RATE = 16000
CAPTURE_SAMPLE_RATE = SAMPLE_RATE
PLAYBACK_SAMPLE_RATE = 22050
CHANNELS = 1
SAMPLE_WIDTH = 2  # int16
FRAMES_PER_BUFFER = 1024  # 64 ms at 16 kHz, 46 ms at 22.05 kHz

#: Token file path written by the audio sidecar at startup.  The main process
#: reads it and presents the token in the ``hello`` frame for authentication.
AUDIO_TOKEN_FILE = Path(os.environ.get("ALAN_HOME", os.getcwd())) / "data" / "audio-sidecar.token"


class SessionMode:
    """Audio session ownership modes."""

    EXCLUSIVE = "exclusive"  # mic and TTS mutually exclusive (default)
    FULL_DUPLEX = "full_duplex"  # mic and TTS may operate simultaneously


class CrossProcessMutex:
    """Windows named mutex for cross-process audio device ownership.

    Kept as a standalone utility for compatibility with existing tests and
    callers.  The audio engine no longer uses it directly: the audio sidecar
    is a singleton process, so mutual exclusion between Neon and CLI is
    provided by construction rather than by a client-side mutex.
    """

    MUTEX_NAME = "AlanAudioDeviceMutex"
    ACQUIRE_TIMEOUT_MS = 5000

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self._name = name
        self._mutex: Optional[int] = None
        self._kernel32 = ctypes.windll.kernel32
        self._owned = False

    def acquire(self, timeout_ms: int = ACQUIRE_TIMEOUT_MS) -> bool:
        if self._owned:
            return True
        try:
            self._mutex = self._kernel32.CreateMutexW(None, False, self._name)
            if not self._mutex:
                return False
            result = self._kernel32.WaitForSingleObject(self._mutex, timeout_ms)
            if result == 0:
                self._owned = True
                return True
            if result == 0x00000102:
                try:
                    self._kernel32.CloseHandle(self._mutex)
                except Exception:
                    pass
                self._mutex = None
                return False
            try:
                self._kernel32.CloseHandle(self._mutex)
            except Exception:
                pass
            self._mutex = None
            return False
        except Exception:
            self._mutex = None
            self._owned = False
            return False

    def release(self) -> bool:
        if not self._owned or self._mutex is None:
            return False
        try:
            ok = self._kernel32.ReleaseMutex(self._mutex)
            try:
                self._kernel32.CloseHandle(self._mutex)
            except Exception:
                pass
        except Exception:
            ok = False
        finally:
            self._mutex = None
            self._owned = False
        return bool(ok)

    @property
    def owned(self) -> bool:
        return self._owned

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


@dataclass(frozen=True)
class PcmFrame:
    """One PCM audio frame with metadata."""

    data: bytes
    sample_rate: int
    channels: int
    sample_width: int
    capture_time_monotonic: float
    sequence: int

    @property
    def duration_seconds(self) -> float:
        """Audio duration represented by this frame's PCM payload."""
        divisor = self.sample_width * self.channels * self.sample_rate
        return len(self.data) / divisor if divisor > 0 else 0.0


class AudioEngine:
    """Logical audio session and coordination layer.

    Connects to the Audio I/O sidecar over WebSocket and manages logical
    microphone and TTS sessions.  Physical device ownership lives in the
    sidecar process.

    Parameters
    ----------
    coordinator:
        An :class:`AudioCoordinator` instance for logical mic/TTS locking.
    sample_rate:
        Sample rate in Hz for capture and playback.  Defaults to 16000 Hz
        (whisper-compatible).
    frames_per_buffer:
        Number of samples per capture/playback frame.  Defaults to 1024
        (64 ms at 16 kHz).
    sidecar_host / sidecar_port:
        Loopback address of the audio sidecar WebSocket server.
    """

    def __init__(
        self,
        coordinator: Optional[AudioCoordinator] = None,
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        frames_per_buffer: int = FRAMES_PER_BUFFER,
        sidecar_host: str = AUDIO_SIDECAR_HOST,
        sidecar_port: int = AUDIO_SIDECAR_PORT,
        playback_sample_rate: Optional[int] = None,
    ) -> None:
        self._coordinator = coordinator
        self._sample_rate = sample_rate
        #: Physical speaker rate.  Defaults to the capture rate for compatibility
        #: with existing callers, but production callers pass 22.05 kHz so Piper
        #: audio is played without a lossy downsample.
        self._playback_sample_rate = (
            playback_sample_rate if playback_sample_rate is not None else sample_rate
        )
        self._frames_per_buffer = frames_per_buffer
        self._sidecar_host = sidecar_host
        self._sidecar_port = sidecar_port

        # ---- Logical ownership state ---------------------------------------
        self._lock = threading.RLock()
        self._mic_owner: Optional[int] = None
        self._tts_owner: Optional[int] = None
        self._cross_process_locked: bool = False
        try:
            self._cross_mutex: Optional[CrossProcessMutex] = CrossProcessMutex()
        except Exception:  # pragma: no cover - non-Windows platforms
            self._cross_mutex = None
        self._session_mode: str = SessionMode.EXCLUSIVE

        # ---- WebSocket client to the audio sidecar -------------------------
        self._ws: Optional[WebSocketClient] = None
        self._ws_connected: bool = False
        self._ws_lock = threading.RLock()  # guards ws state, auth state, pending map
        self._connect_lock = threading.Lock()  # serialises connection attempts
        self._pending_requests: dict[str, tuple[threading.Event, Optional[dict]]] = {}
        self._request_counter: int = 0
        #: Auth token read from the sidecar's token file.  Never logged.
        self._auth_token: Optional[str] = None
        #: Authenticated client identity returned by the sidecar in hello.ack.
        self._client_id: Optional[str] = None
        #: Sidecar-assigned session ids for active capture/playback.
        self._capture_session_id: Optional[str] = None
        self._playback_session_id: Optional[str] = None

        # ---- Capture frame buffer (sidecar -> main process -> whisper) -----
        self._capture_buffer: deque[PcmFrame] = deque()
        # One re-entrant lock guards the capture deque AND its accounting.
        # Using two different locks let a pop race with a duration decrement,
        # which left stale seconds in _capture_buffer_total_seconds.
        self._capture_buffer_lock = threading.RLock()
        self._capture_buffer_total_seconds: float = 0.0
        self._max_reference_seconds: float = 10.0
        # Share the capture lock so wait/notify and buffer mutation cannot
        # observe half-updated state.
        self._capture_condition = threading.Condition(self._capture_buffer_lock)
        self._capture_frames_received = 0
        self._capture_frames_dropped = 0

        # ---- Output buffer (playback PCM sent to sidecar) ------------------
        self._output_buffer: deque[bytes] = deque()
        self._output_buffer_lock = threading.Lock()
        self._output_buffer_bytes: int = 0
        self._output_max_buffer_seconds: float = 2.0
        self._output_max_bytes: int = int(
            self._playback_sample_rate
            * SAMPLE_WIDTH
            * CHANNELS
            * self._output_max_buffer_seconds
        )
        self._output_frames_submitted = 0
        self._output_frames_dropped = 0

        # ---- Playback timeline ---------------------------------------------
        self._playback_start_monotonic: Optional[float] = None
        self._playback_samples_consumed: int = 0
        self._playback_lock = threading.Lock()

        # ---- Timing / drift ------------------------------------------------
        self._timing_stats: dict = {}
        self._input_callback_times: deque[float] = deque(maxlen=1000)
        self._output_callback_times: deque[float] = deque(maxlen=1000)

        # ---- Lifecycle -----------------------------------------------------
        self._started: bool = False
        self._shutdown: bool = False

        atexit.register(self.shutdown)

    # ------------------------------------------------------------------
    # WebSocket connection to the audio sidecar
    # ------------------------------------------------------------------

    @staticmethod
    def _read_auth_token() -> Optional[str]:
        """Read and validate the sidecar token file.

        Returns ``None`` for a missing, empty, unreadable or malformed file so
        callers fail closed instead of sending unauthenticated commands.
        """
        try:
            raw = AUDIO_TOKEN_FILE.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
        token = raw.strip()
        if not token or any(ch.isspace() for ch in token):
            return None
        return token

    def _reset_connection_state(self, *, close_socket: bool = False) -> None:
        """Clear pending requests and all sensitive per-connection state."""
        with self._ws_lock:
            ws = self._ws
            pending = dict(self._pending_requests)
            self._pending_requests.clear()
            self._auth_token = None
            self._client_id = None
            self._ws_connected = False
            if close_socket:
                self._ws = None
        if close_socket and ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        for event, result_holder in pending.values():
            result_holder[0] = None
            event.set()

    def _connect_sidecar(self) -> bool:
        """Connect, authenticate and validate the sidecar hello handshake.

        The WebSocket reader thread must exist before the hello is sent, so
        this method deliberately does not hold ``_ws_lock`` while waiting for
        the reply.  ``_connect_lock`` serialises concurrent attempts instead.
        """
        with self._connect_lock:
            with self._ws_lock:
                if (
                    self._ws is not None
                    and self._ws_connected
                    and self._ws.is_connected()
                ):
                    return True

            token = self._read_auth_token()
            if token is None:
                logger.warning(
                    "audio sidecar auth token unavailable; refusing to connect"
                )
                self._reset_connection_state(close_socket=True)
                return False

            try:
                ws = WebSocketClient(
                    f"ws://{self._sidecar_host}:{self._sidecar_port}/",
                    on_message=self._on_ws_message,
                    on_open=self._on_ws_open,
                    on_close=self._on_ws_close,
                    timeout=2.0,
                )
            except (OSError, WebSocketError) as exc:
                logger.warning("could not create audio sidecar client: %s", exc)
                self._reset_connection_state(close_socket=True)
                return False

            with self._ws_lock:
                self._ws = ws
                self._auth_token = token

            try:
                ws.connect()
            except (OSError, WebSocketError) as exc:
                logger.warning(
                    "could not connect to audio sidecar at %s:%s: %s",
                    self._sidecar_host, self._sidecar_port, exc,
                )
                self._reset_connection_state(close_socket=True)
                return False

            # Hello is sent only after connect() returns (reader thread ready).
            request_id = uuid.uuid4().hex[:12]
            reply = self._send_control(
                {
                    "type": "hello",
                    "protocol_version": PROTOCOL_VERSION,
                    "token": token,
                    "request_id": request_id,
                },
                timeout=2.0,
                allow_reconnect=False,
            )
            if not self._validate_hello(reply, request_id):
                logger.warning("audio sidecar hello handshake failed")
                self._reset_connection_state(close_socket=True)
                return False

            with self._ws_lock:
                self._client_id = reply.get("client_id")  # type: ignore[union-attr]
                self._ws_connected = ws.is_connected()
            return bool(self._ws_connected)

    @staticmethod
    def _validate_hello(reply: Optional[dict], request_id: str) -> bool:
        """Return True only for a fully valid, correlated hello acknowledgement."""
        if not isinstance(reply, dict):
            return False
        if reply.get("type") != "hello.ack":
            return False
        if reply.get("status") != "ok":
            return False
        version = reply.get("protocol_version")
        if isinstance(version, bool) or not isinstance(version, int):
            return False
        if version != PROTOCOL_VERSION:
            return False
        client_id = reply.get("client_id")
        if not isinstance(client_id, str) or not client_id.strip():
            return False
        if reply.get("request_id") != request_id:
            return False
        return True

    def _ensure_sidecar(self) -> bool:
        """Ensure an authenticated WebSocket connection to the sidecar exists."""
        with self._ws_lock:
            if (
                self._ws is not None
                and self._ws_connected
                and self._ws.is_connected()
            ):
                return True
        return self._connect_sidecar()

    def _ensure_pa(self) -> bool:
        """Stub for API compatibility — PyAudio is not in the main process.

        Always returns False: the audio sidecar owns all physical devices.
        Kept so that tests patching _ensure_pa continue to work.
        """
        return False

    def _send_control(
        self,
        payload: dict,
        timeout: float = 5.0,
        *,
        allow_reconnect: bool = True,
    ) -> Optional[dict]:
        """Send an authenticated JSON control frame and wait for its reply.

        Every control frame carries a unique ``request_id``; the sidecar echoes
        it in the matching response.  A fresh id may be supplied in *payload*
        (used by the hello handshake).  Returns the reply dict, or None on
        failure.  ``allow_reconnect=False`` prevents recursive connection
        attempts from inside the handshake.
        """
        if allow_reconnect:
            if not self._ensure_sidecar():
                return None
        with self._ws_lock:
            ws = self._ws
            connected = self._ws_connected
            token = self._auth_token

        if ws is None or not ws.is_connected():
            return None

        payload = dict(payload)
        if payload.get("type") == "hello":
            if not payload.get("token"):
                logger.warning("refusing to send unauthenticated hello")
                return None
        else:
            if not token or not connected:
                logger.warning("refusing to send unauthenticated sidecar control")
                return None
            payload["token"] = token

        request_id = payload.get("request_id") or uuid.uuid4().hex[:12]
        payload["request_id"] = request_id
        event = threading.Event()
        result_holder: list[Optional[dict]] = [None]
        with self._ws_lock:
            self._pending_requests[request_id] = (event, result_holder)
        try:
            ws.send_text(json.dumps(payload))
            if not event.wait(timeout):
                logger.warning("sidecar request %s timed out", request_id)
                return None
            return result_holder[0]
        finally:
            with self._ws_lock:
                self._pending_requests.pop(request_id, None)

    def _on_ws_open(self) -> None:
        # The socket being open is not sufficient: _ws_connected is set only
        # after a validated hello.ack.  The reader thread already exists here
        # (WebSocketClient starts it before on_open) but no request is sent in
        # this callback; hello follows connect() in _connect_sidecar().
        return

    def _on_ws_close(self) -> None:
        self._reset_connection_state()
        logger.warning("audio sidecar WebSocket connection closed")

    def _on_ws_message(self, data: bytes, is_binary: bool) -> None:
        """Dispatch incoming WebSocket messages from the sidecar."""
        if is_binary:
            # Captured PCM frame from the sidecar microphone.
            self._handle_capture_frame(data)
            return
        try:
            msg = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            logger.warning("received invalid JSON from sidecar")
            return
        if not isinstance(msg, dict):
            logger.warning("received non-object JSON from sidecar")
            return

        # State transitions must happen even for correlated responses; doing
        # this before completing the pending request keeps both paths identical.
        self._apply_sidecar_state(msg)

        request_id = msg.get("request_id")
        if request_id:
            with self._ws_lock:
                entry = self._pending_requests.pop(request_id, None)
            if entry:
                event, result_holder = entry
                result_holder[0] = msg
                event.set()

    def _apply_sidecar_state(self, msg: dict) -> None:
        """Apply response-driven session state changes under the engine lock."""
        mtype = msg.get("type")
        if mtype == "error" and msg.get("code") == "unauthorized":
            with self._ws_lock:
                self._auth_token = None
                self._client_id = None
                self._ws_connected = False
            logger.warning("audio sidecar rejected engine credentials")
            return

        with self._lock:
            if mtype == "capture.started":
                self._capture_session_id = msg.get("session_id")
                logger.info(
                    "capture started session=%s device=%s",
                    self._capture_session_id, msg.get("device_index"),
                )
            elif mtype == "capture.stopped":
                self._capture_session_id = None
                logger.info("capture stopped")
            elif mtype == "playback.started":
                self._playback_session_id = msg.get("session_id")
                # The sidecar knows when the speaker stream actually opened.
                # Prefer that observed anchor over the local submission time.
                started = msg.get("started_monotonic")
                self.register_playback_start(
                    float(started) if started is not None else time.monotonic()
                )
                logger.info("playback started session=%s", self._playback_session_id)
            elif mtype == "playback.progress":
                # Unsolicited event: the physical output callback consumed PCM.
                delta = int(msg.get("frames_delta") or 0)
                if delta > 0:
                    self.register_playback_frames(delta)
            elif mtype == "playback.stopped":
                self._playback_session_id = None
                self.clear_playback_timeline()
                logger.info("playback stopped")
            elif mtype == "playback.done":
                self.clear_playback_timeline()
                logger.info("playback done playback_id=%s", msg.get("playback_id"))
            elif mtype == "error":
                logger.warning("sidecar error: %s", msg.get("message"))

    def _handle_capture_frame(self, data: bytes) -> None:
        """Store a captured PCM frame in the bounded capture buffer."""
        frame = PcmFrame(
            data=data,
            sample_rate=self._sample_rate,
            channels=1,
            sample_width=2,
            capture_time_monotonic=time.monotonic(),
            sequence=0,  # assigned below
        )
        with self._capture_buffer_lock:
            self._capture_frames_received += 1
            # Reuse a simple counter for sequence.
            frame = PcmFrame(
                data=frame.data,
                sample_rate=frame.sample_rate,
                channels=frame.channels,
                sample_width=frame.sample_width,
                capture_time_monotonic=frame.capture_time_monotonic,
                sequence=self._capture_frames_received,
            )
            self._capture_buffer.append(frame)
            self._capture_buffer_total_seconds += (
                frame.duration_seconds
            )
            while (
                self._capture_buffer_total_seconds > self._max_reference_seconds
                and len(self._capture_buffer) > 1
            ):
                old = self._capture_buffer.popleft()
                self._capture_buffer_total_seconds -= (
                    old.duration_seconds
                )
                self._capture_frames_dropped += 1
        with self._capture_condition:
            self._capture_condition.notify_all()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, mode: str = SessionMode.EXCLUSIVE) -> None:
        """Initialise the audio engine.

        Idempotent — calling start() again with the same mode is a no-op.
        Does NOT connect to the sidecar eagerly; the WebSocket connection is
        established lazily on first use (_ensure_sidecar) so tests and
        sidecar-unavailable scenarios don't block on connection retries.
        """
        with self._lock:
            if self._shutdown:
                raise RuntimeError("audio engine has been shut down")
            if self._started and self._session_mode == mode:
                return
            if self._started and self._session_mode != mode:
                raise RuntimeError(
                    f"audio engine already started in {self._session_mode} mode; "
                    f"cannot switch to {mode} without shutdown"
                )
            self._session_mode = mode
            self._started = True

    def shutdown(self) -> None:
        """Release all logical sessions and close the sidecar connection.

        Idempotent and safe to call from any thread.
        """
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            self._mic_owner = None
            self._tts_owner = None
            cross_mutex = self._cross_mutex if self._cross_process_locked else None
            self._cross_process_locked = False
            capture_id = self._capture_session_id
            playback_id = self._playback_session_id
            self._capture_session_id = None
            self._playback_session_id = None

        # Do not hold _lock while waiting for sidecar replies: the reader
        # thread needs it to apply response-driven state transitions.
        if capture_id is not None:
            try:
                self._send_control({"type": "capture.stop"}, timeout=2.0)
            except Exception:
                pass
        if playback_id is not None:
            try:
                self._send_control({"type": "playback.stop"}, timeout=2.0)
            except Exception:
                pass
        if cross_mutex is not None:
            try:
                cross_mutex.release()
            except Exception:
                pass

        # Close WebSocket and clear authentication state.
        self._reset_connection_state(close_socket=True)

        # Clear buffers.
        with self._capture_buffer_lock:
            self._capture_buffer.clear()
            self._capture_buffer_total_seconds = 0.0

    # ------------------------------------------------------------------
    # Public query
    # ------------------------------------------------------------------

    def is_started(self) -> bool:
        with self._lock:
            return self._started and not self._shutdown

    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def session_mode(self) -> str:
        with self._lock:
            return self._session_mode

    def mic_owner(self) -> Optional[int]:
        with self._lock:
            return self._mic_owner

    def tts_owner(self) -> Optional[int]:
        with self._lock:
            return self._tts_owner

    def can_capture_mic(self) -> bool:
        with self._lock:
            if self._session_mode == SessionMode.FULL_DUPLEX:
                return True
            return self._mic_owner is None

    def can_play_tts(self) -> bool:
        with self._lock:
            if self._session_mode == SessionMode.FULL_DUPLEX:
                return True
            return self._tts_owner is None

    def sidecar_connected(self) -> bool:
        """Return True only after a validated hello handshake."""
        with self._ws_lock:
            return (
                self._ws is not None
                and self._ws_connected
                and self._ws.is_connected()
            )

    # ------------------------------------------------------------------
    # Logical microphone ownership
    # ------------------------------------------------------------------

    def reserve_mic(
        self,
        thread_id: Optional[int] = None,
        *,
        require_sidecar: bool = False,
    ) -> bool:
        """Reserve the logical microphone session via the audio sidecar.

        Sends capture.start to the sidecar, which opens the physical
        microphone stream.  Only one capture session may be active at a time.

        If the sidecar is unreachable, the logical reservation still succeeds
        (capture frames cannot be delivered until the sidecar returns), but the
        caller is marked as the logical mic owner so that exclusive-mode
        arbitration continues to work.
        """
        thread_id = thread_id or threading.get_ident()
        with self._lock:
            if not self._started or self._shutdown:
                return False
            if self._mic_owner == thread_id:
                return True  # reentrant
            if self._mic_owner is not None:
                return False  # another thread owns the mic
            if self._session_mode == SessionMode.EXCLUSIVE:
                if self._tts_owner is not None:
                    return False  # TTS holds the resource in exclusive mode

        # Ask the sidecar to open the physical microphone (best-effort).
        sidecar_ok = False
        reply = self._send_control(
            {
                "type": "capture.start",
                "device_index": None,
                "sample_rate": self._sample_rate,
                "channels": 1,
                "frames_per_buffer": self._frames_per_buffer,
            },
            timeout=5.0,
        )
        if reply is not None and reply.get("type") == "capture.started":
            sidecar_ok = True
            with self._lock:
                self._capture_session_id = reply.get("session_id")
        elif reply is None:
            if require_sidecar:
                logger.warning("audio sidecar unreachable; microphone cannot be opened")
                return False
            logger.warning(
                "audio sidecar unreachable; mic reserved logically but physical "
                "device not opened"
            )
        elif require_sidecar and reply.get("type") != "capture.started":
            logger.warning("audio sidecar refused capture.start: %s", reply.get("type"))
            return False

        with self._lock:
            self._mic_owner = thread_id
        logger.info(
            "mic reserved thread=%s session=%s sidecar_ok=%s",
            thread_id, self._capture_session_id, sidecar_ok,
        )
        return True

    def release_mic(self, thread_id: Optional[int] = None) -> bool:
        """Release the logical microphone session."""
        thread_id = thread_id or threading.get_ident()
        with self._lock:
            if self._mic_owner != thread_id:
                return False
            self._mic_owner = None
            sid = self._capture_session_id
            self._capture_session_id = None

        try:
            self._send_control({"type": "capture.stop"}, timeout=2.0)
        except Exception:
            pass
        logger.info("mic released thread=%s session=%s", thread_id, sid)
        return True

    # ------------------------------------------------------------------
    # Logical TTS ownership
    # ------------------------------------------------------------------

    def reserve_tts(self, thread_id: Optional[int] = None) -> bool:
        """Reserve the logical TTS playback session via the audio sidecar.

        Sends playback.start to the sidecar, which opens the physical
        speaker output stream.

        If the sidecar is unreachable, the logical reservation still succeeds
        (playback cannot be delivered until the sidecar returns), but the
        caller is marked as the logical TTS owner so that exclusive-mode
        arbitration continues to work.
        """
        thread_id = thread_id or threading.get_ident()
        with self._lock:
            if not self._started or self._shutdown:
                return False
            if self._tts_owner == thread_id:
                return True  # reentrant
            if self._tts_owner is not None:
                return False  # another thread owns TTS
            if self._session_mode == SessionMode.EXCLUSIVE:
                if self._mic_owner is not None:
                    return False  # mic holds the resource in exclusive mode

        # Ask the sidecar to open the physical speaker (best-effort).
        sidecar_ok = False
        reply = self._send_control(
            {
                "type": "playback.start",
                "sample_rate": self._playback_sample_rate,
                "channels": 1,
                "frames_per_buffer": self._frames_per_buffer,
            },
            timeout=5.0,
        )
        if reply is not None and reply.get("type") == "playback.started":
            sidecar_ok = True
            with self._lock:
                self._playback_session_id = reply.get("session_id")
        elif reply is None:
            logger.warning(
                "audio sidecar unreachable; tts reserved logically but physical "
                "device not opened"
            )

        with self._lock:
            self._tts_owner = thread_id
        logger.info(
            "tts reserved thread=%s session=%s sidecar_ok=%s",
            thread_id, self._playback_session_id, sidecar_ok,
        )
        return True

    def release_tts(self, thread_id: Optional[int] = None) -> bool:
        """Release the logical TTS playback session."""
        thread_id = thread_id or threading.get_ident()
        with self._lock:
            if self._tts_owner != thread_id:
                return False
            self._tts_owner = None
            sid = self._playback_session_id
            self._playback_session_id = None

        try:
            self._send_control({"type": "playback.stop"}, timeout=2.0)
        except Exception:
            pass
        logger.info("tts released thread=%s session=%s", thread_id, sid)
        return True

    # ------------------------------------------------------------------
    # Cross-process ownership (shim for API compatibility)
    #
    # The audio sidecar is a singleton process, so mutual exclusion between
    # Neon and CLI is provided by construction rather than by a client-side
    # mutex.  These methods retain the CrossProcessMutex API for callers and
    # tests but operate on logical session state; physical device exclusion is
    # enforced by the sidecar itself.
    # ------------------------------------------------------------------

    def acquire_cross_process_lock(self, timeout_ms: int = 5000) -> bool:
        """Acquire the cross-process audio ownership lock (logical shim).

        Delegates to the sidecar-based single-owner model: returns True when
        this process can proceed (no other live sidecar owner is known).
        """
        with self._lock:
            if self._cross_process_locked:
                return True
            mutex = self._cross_mutex
        if mutex is None or not mutex.acquire(timeout_ms):
            # Never report a lock we do not actually hold: Neom/CLI would both
            # believe they own the device and fight over it at the sidecar.
            return False
        with self._lock:
            self._cross_process_locked = True
        return True

    def release_cross_process_lock(self) -> bool:
        """Release the cross-process audio ownership lock."""
        with self._lock:
            if not self._cross_process_locked:
                return False
            self._cross_process_locked = False
            mutex = self._cross_mutex
        if mutex is not None:
            mutex.release()
        return True

    @property
    def cross_process_locked(self) -> bool:
        with self._lock:
            return self._cross_process_locked

    # ------------------------------------------------------------------
    # Stream lifecycle shims (API compatibility)
    #
    # The main process no longer opens PyAudio streams directly; the sidecar
    # does.  These methods retain the old API but operate through the sidecar
    # WebSocket.  When the sidecar is unavailable they return False so that
    # callers can fall back explicitly.
    # ------------------------------------------------------------------

    def open_mic_stream(self, callback: Callable) -> bool:
        """Request the sidecar to open the microphone input stream.

        The *callback* parameter is retained for API compatibility; the
        sidecar delivers captured frames over the WebSocket instead.
        """
        # The physical stream is opened by reserve_mic() via capture.start.
        # Without a reservation this shim would report success while nobody
        # owns the device, so reject it rather than lie to the caller.
        with self._lock:
            if self._mic_owner != threading.get_ident():
                logger.warning("microphone stream requested without a reservation")
                return False
        return self._ensure_sidecar()

    def close_mic_stream(self) -> None:
        """Request the sidecar to close the microphone input stream."""
        self.stop_mic_capture()

    def open_output_stream(self, callback: Callable) -> bool:
        """Request the sidecar to open the speaker output stream.

        The *callback* parameter is retained for API compatibility; the
        sidecar consumes PCM submitted via submit_output_frame().
        """
        with self._lock:
            if self._tts_owner != threading.get_ident():
                logger.warning("output stream requested without a reservation")
                return False
        return self._ensure_sidecar()

    def close_output_stream(self) -> None:
        """Request the sidecar to close the speaker output stream."""
        self.stop_playback()

    def start_mic_capture(self, callback: Callable) -> bool:
        """Start background microphone capture (logical shim).

        The sidecar owns the physical stream; this records the logical session
        and returns True only when this thread holds the mic reservation and
        the sidecar is reachable.
        """
        with self._lock:
            if self._mic_owner != threading.get_ident():
                logger.warning("mic capture requested without a reservation")
                return False
        return self._ensure_sidecar()

    def stop_mic_capture(self) -> None:
        """Stop background microphone capture (logical shim)."""
        # release_mic handles the sidecar capture.stop; here we just clear
        # any locally buffered frames.
        with self._capture_buffer_lock:
            self._capture_buffer.clear()
            self._capture_buffer_total_seconds = 0.0

    def stop_playback(self) -> None:
        """Stop background playback (logical shim)."""
        # release_tts handles the sidecar playback.stop; here we just clear
        # any locally buffered frames.
        with self._output_buffer_lock:
            self._output_buffer.clear()
            self._output_buffer_bytes = 0

    # ------------------------------------------------------------------
    # Output buffer (playback PCM queued for the sidecar)
    # ------------------------------------------------------------------

    def submit_output_frame(
        self,
        data: bytes,
        sample_rate: int,
        channels: int,
        sample_width: int,
        submit_time_monotonic: Optional[float] = None,
    ) -> int:
        """Submit PCM to the audio sidecar for playback via WebSocket binary.

        Stores locally in the output buffer and returns a sequence number,
        then attempts to forward to the sidecar.  Returns -1 only if the
        frame could not be queued locally.
        """
        seq = self._output_frames_submitted + 1
        frame = PcmFrame(
            data=data,
            sample_rate=sample_rate,
            channels=channels,
            sample_width=sample_width,
            capture_time_monotonic=submit_time_monotonic or time.monotonic(),
            sequence=seq,
        )
        with self._output_buffer_lock:
            self._output_frames_submitted = seq
            self._output_buffer_bytes += len(data)
            self._output_buffer.append(frame)
            # Enforce bounded buffer: drop oldest if full.
            while (
                self._output_buffer_bytes > self._output_max_bytes
                and len(self._output_buffer) > 1
            ):
                old = self._output_buffer.popleft()
                self._output_buffer_bytes -= len(old.data)
                self._output_frames_dropped += 1

        # Forward to the sidecar only if already connected (best-effort,
        # never blocks).  A new connection is established lazily when
        # reserve_mic/reserve_tts is called.
        if self._ws is not None and self._ws.is_connected():
            try:
                self._ws.send_binary(data)
            except Exception as exc:  # pragma: no cover - network failure is non-fatal
                logger.warning("failed to forward playback PCM to sidecar: %s", exc)

        with self._playback_lock:
            self._playback_samples_consumed += len(data) // (sample_width * channels)
        return seq

    def get_output_frame(self, frame_size_bytes: int) -> bytes:
        """Pop one PCM frame from the output buffer (or silence if empty).

        In the sidecar architecture the main process pushes PCM to the sidecar
        rather than pulling it, so this shim returns silence when empty.
        """
        with self._output_buffer_lock:
            if self._output_buffer:
                frame = self._output_buffer.popleft()
                chunk = frame.data
                self._output_buffer_bytes -= len(chunk)
                if len(chunk) < frame_size_bytes:
                    chunk = chunk + b"\x00" * (frame_size_bytes - len(chunk))
                elif len(chunk) > frame_size_bytes:
                    chunk = chunk[:frame_size_bytes]
                return chunk
            return b"\x00" * frame_size_bytes

    def output_buffer_frame_count(self) -> int:
        with self._output_buffer_lock:
            return len(self._output_buffer)

    def output_buffer_bytes(self) -> int:
        with self._output_buffer_lock:
            return self._output_buffer_bytes

    def clear_output_buffer(self) -> None:
        with self._output_buffer_lock:
            self._output_buffer.clear()
            self._output_buffer_bytes = 0

    # ------------------------------------------------------------------
    # Timing / drift shims (API compatibility)
    # ------------------------------------------------------------------

    def record_input_timestamp(self, t: float) -> None:
        """Record a microphone callback timestamp for drift measurement."""
        with self._lock:
            self._input_callback_times.append(t)

    def record_output_timestamp(self, t: float) -> None:
        """Record a TTS output callback timestamp for drift measurement."""
        with self._lock:
            self._output_callback_times.append(t)

    def measure_clock_drift(self) -> dict:
        """Return timing/drift diagnostics from recorded callback timestamps."""
        with self._lock:
            input_times = list(self._input_callback_times)
            output_times = list(self._output_callback_times)

        if len(input_times) < 2 or len(output_times) < 2:
            return {}

        input_span = input_times[-1] - input_times[0]
        output_span = output_times[-1] - output_times[0]

        if input_span <= 0 or output_span <= 0:
            return {}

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

    def clear_timing(self) -> None:
        """Clear timing diagnostics (logical shim)."""
        with self._lock:
            self._timing_stats = {}

    # ------------------------------------------------------------------
    # Capture frame transport (sidecar -> main process -> whisper)
    # ------------------------------------------------------------------

    def submit_mic_capture_frame(
        self,
        data: bytes,
        sample_rate: int,
        channels: int,
        sample_width: int,
        capture_time_monotonic: Optional[float] = None,
    ) -> int:
        """Called by the PyAudio mic callback in the sidecar to deliver a frame.

        In this architecture, frames arrive from the sidecar via WebSocket
        (handled in _handle_capture_frame), so this method is kept for API
        compatibility but frames normally arrive through _handle_capture_frame.
        Returns the sequence number assigned to the frame.
        """
        if capture_time_monotonic is None:
            capture_time_monotonic = time.monotonic()
        frame = PcmFrame(
            data=data,
            sample_rate=sample_rate,
            channels=channels,
            sample_width=sample_width,
            capture_time_monotonic=capture_time_monotonic,
            sequence=0,
        )
        with self._capture_buffer_lock:
            self._capture_frames_received += 1
            frame = PcmFrame(
                data=frame.data,
                sample_rate=frame.sample_rate,
                channels=frame.channels,
                sample_width=frame.sample_width,
                capture_time_monotonic=frame.capture_time_monotonic,
                sequence=self._capture_frames_received,
            )
            self._capture_buffer.append(frame)
            self._capture_buffer_total_seconds += (
                frame.duration_seconds
            )
            while (
                self._capture_buffer_total_seconds > self._max_reference_seconds
                and len(self._capture_buffer) > 1
            ):
                old = self._capture_buffer.popleft()
                self._capture_buffer_total_seconds -= (
                    old.duration_seconds
                )
                self._capture_frames_dropped += 1
        with self._capture_condition:
            self._capture_condition.notify_all()
        return frame.sequence

    def submit_frame(
        self,
        data: bytes,
        sample_rate: int,
        channels: int,
        sample_width: int,
        capture_time_monotonic: Optional[float] = None,
    ) -> int:
        """Backward-compatible alias for :meth:`submit_mic_capture_frame`.

        Submits one PCM frame to the reference buffer (TTS playback history).
        Returns the sequence number assigned to the frame.
        """
        return self.submit_mic_capture_frame(
            data=data,
            sample_rate=sample_rate,
            channels=channels,
            sample_width=sample_width,
            capture_time_monotonic=capture_time_monotonic,
        )

    # ------------------------------------------------------------------
    # Reference PCM buffer (TTS playback history)
    # ------------------------------------------------------------------

    def get_reference_buffer(self) -> list[PcmFrame]:
        """Return a copy of all frames currently in the reference buffer."""
        with self._capture_buffer_lock:
            return list(self._capture_buffer)

    def clear_reference_buffer(self) -> None:
        """Drop all buffered reference frames."""
        with self._capture_buffer_lock:
            self._capture_buffer.clear()
            self._capture_buffer_total_seconds = 0.0

    def buffer_frame_count(self) -> int:
        """Return the number of frames currently buffered."""
        with self._capture_buffer_lock:
            return len(self._capture_buffer)

    def buffer_duration_seconds(self) -> float:
        """Return the total duration (seconds) of frames currently buffered."""
        with self._capture_buffer_lock:
            return self._capture_buffer_total_seconds

    def get_mic_capture_frame(self, timeout: float = 0.0) -> Optional[PcmFrame]:
        """Retrieve the next captured mic frame for the whisper transport.

        Blocks up to ``timeout`` seconds waiting for a frame.  Returns None
        when no frame is available within the timeout.
        """
        deadline = time.monotonic() + timeout
        with self._capture_condition:
            while not self._capture_buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._capture_condition.wait(timeout=remaining)
            frame = self._capture_buffer.popleft()
            # A pop must give its seconds back, or the bounded buffer thinks it
            # is full long after the frames have been consumed.
            self._capture_buffer_total_seconds -= frame.duration_seconds
            if self._capture_buffer_total_seconds < 0:
                self._capture_buffer_total_seconds = 0.0
            return frame

    def clear_capture_buffer(self) -> None:
        with self._capture_buffer_lock:
            self._capture_buffer.clear()
            self._capture_buffer_total_seconds = 0.0

    def capture_stats(self) -> dict:
        with self._capture_buffer_lock:
            return {
                "mic_frames_captured": self._capture_frames_received,
                "mic_frames_dropped": self._capture_frames_dropped,
                "capture_frames_received": self._capture_frames_received,
                "capture_frames_dropped": self._capture_frames_dropped,
                "capture_buffer_frames": len(self._capture_buffer),
                "capture_buffer_seconds": self._capture_buffer_total_seconds,
                "capture_session_id": self._capture_session_id,
                "output_frames_submitted": self._output_frames_submitted,
                "output_frames_dropped": self._output_frames_dropped,
            }

    # ------------------------------------------------------------------
    # Playback timeline
    # ------------------------------------------------------------------

    def register_playback_start(self, start_time_monotonic: float) -> None:
        with self._playback_lock:
            self._playback_start_monotonic = start_time_monotonic
            self._playback_samples_consumed = 0

    def register_playback_frames(self, frames_consumed: int) -> None:
        with self._playback_lock:
            self._playback_samples_consumed += frames_consumed

    def clear_playback_timeline(self) -> None:
        """Forget the old utterance's audible position after playback ends."""
        with self._playback_lock:
            self._playback_start_monotonic = None
            self._playback_samples_consumed = 0

    def get_playback_position_monotonic(self) -> Optional[float]:
        with self._playback_lock:
            if self._playback_start_monotonic is None:
                return None
            frames_consumed = self._playback_samples_consumed
            duration_seconds = (
                frames_consumed / self._playback_sample_rate
                if self._playback_sample_rate > 0
                else 0.0
            )
            return self._playback_start_monotonic + duration_seconds

    # ------------------------------------------------------------------
    # Timing / drift
    # ------------------------------------------------------------------

    def timing_stats(self) -> dict:
        """Return timing/drift diagnostics from the audio sidecar."""
        with self._lock:
            return dict(self._timing_stats)

    def update_timing_stats(self, stats: dict) -> None:
        """Update timing stats (called when sidecar timing info is received)."""
        with self._lock:
            self._timing_stats = stats

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def get_stream_status(self) -> dict:
        with self._lock:
            return {
                "mic_owner": self._mic_owner,
                "tts_owner": self._tts_owner,
                "session_mode": self._session_mode,
                "started": self._started,
                "shutdown": self._shutdown,
                "mic_stream_active": self._capture_session_id is not None,
                "tts_stream_active": self._playback_session_id is not None,
                "sidecar_connected": self.sidecar_connected(),
                "capture_session_id": self._capture_session_id,
                "playback_session_id": self._playback_session_id,
                "sample_rate": self._sample_rate,
                "playback_sample_rate": self._playback_sample_rate,
                "frames_per_buffer": self._frames_per_buffer,
            }

    def get_timing_status(self) -> dict:
        with self._lock:
            drift = self.timing_stats()
            return {
                "input_callback_count": drift.get("input_count", 0),
                "output_callback_count": drift.get("output_count", 0),
                "drift": drift,
            }

    def mic_capture_stats(self) -> dict:
        return self.capture_stats()

    # ------------------------------------------------------------------
    # Connection and health
    # ------------------------------------------------------------------

    def connect(self) -> bool:
        """Explicitly connect to the audio sidecar.

        Returns ``True`` when the WebSocket connection to the sidecar is
        established.  Best-effort: returns ``False`` if the sidecar is not
        running.
        """
        return self._ensure_sidecar()

    def health(self) -> dict:
        """Return a health summary for the audio subsystem.

        Includes sidecar connectivity, capture/playback session state, and
        timing/drift diagnostics.
        """
        with self._lock:
            return {
                "engine_started": self._started,
                "engine_shutdown": self._shutdown,
                "sidecar_connected": self.sidecar_connected(),
                "mic_owner": self._mic_owner,
                "tts_owner": self._tts_owner,
                "capture_session_id": self._capture_session_id,
                "playback_session_id": self._playback_session_id,
                "drift": self.timing_stats(),
            }

    # ------------------------------------------------------------------
    # Playback control
    # ------------------------------------------------------------------

    def cancel_playback(self) -> bool:
        """Cancel the current playback session.

        Returns ``True`` if playback was active and has been cancelled,
        ``False`` if no playback session was active.
        """
        with self._lock:
            if self._playback_session_id is None:
                return False
            sid = self._playback_session_id
            self._playback_session_id = None
            self._tts_owner = None

        try:
            self._send_control({"type": "playback.stop"}, timeout=2.0)
        except Exception:
            pass
        logger.info("playback cancelled session=%s", sid)
        return True

    def get_playback_status(self) -> dict:
        """Return the current playback status."""
        with self._lock:
            return {
                "playback_session_id": self._playback_session_id,
                "playback_active": self._playback_session_id is not None,
                "playback_samples_consumed": self._playback_samples_consumed,
                "playback_position_monotonic": self.get_playback_position_monotonic(),
                "sidecar_connected": self.sidecar_connected(),
            }
