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
from typing import Callable, Optional

from .audio_coordinator import AudioCoordinator
from .audio_ws_client import WebSocketClient, WebSocketError

logger = logging.getLogger("alan.audio_engine")

PROTOCOL_VERSION = 1
AUDIO_SIDECAR_PORT = int(os.environ.get("AUDIO_PORT", "8183"))
AUDIO_SIDECAR_HOST = os.environ.get("AUDIO_HOST", "127.0.0.1")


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
        sample_rate: int = 16000,
        frames_per_buffer: int = 1024,
        sidecar_host: str = AUDIO_SIDECAR_HOST,
        sidecar_port: int = AUDIO_SIDECAR_PORT,
    ) -> None:
        self._coordinator = coordinator
        self._sample_rate = sample_rate
        self._frames_per_buffer = frames_per_buffer
        self._sidecar_host = sidecar_host
        self._sidecar_port = sidecar_port

        # ---- Logical ownership state ---------------------------------------
        self._lock = threading.RLock()
        self._mic_owner: Optional[int] = None
        self._tts_owner: Optional[int] = None
        self._cross_process_locked: bool = False
        self._session_mode: str = SessionMode.EXCLUSIVE

        # ---- WebSocket client to the audio sidecar -------------------------
        self._ws: Optional[WebSocketClient] = None
        self._ws_connected: bool = False
        self._ws_lock = threading.RLock()  # reentrant: _on_ws_open calls _send_control
        self._pending_requests: dict[str, tuple[threading.Event, Optional[dict]]] = {}
        self._request_counter: int = 0
        #: Sidecar-assigned session ids for active capture/playback.
        self._capture_session_id: Optional[str] = None
        self._playback_session_id: Optional[str] = None

        # ---- Capture frame buffer (sidecar -> main process -> whisper) -----
        self._capture_buffer: deque[PcmFrame] = deque()
        self._capture_buffer_lock = threading.Lock()
        self._capture_buffer_total_seconds: float = 0.0
        self._capture_max_buffer_seconds: float = 2.0
        self._max_reference_seconds: float = 10.0
        self._capture_condition = threading.Condition()
        self._capture_frames_received = 0
        self._capture_frames_dropped = 0

        # ---- Output buffer (playback PCM sent to sidecar) ------------------
        self._output_buffer: deque[bytes] = deque()
        self._output_buffer_lock = threading.Lock()
        self._output_buffer_bytes: int = 0
        self._output_max_buffer_seconds: float = 2.0
        self._output_max_bytes: int = int(
            self._sample_rate * SAMPLE_WIDTH * CHANNELS * self._output_max_buffer_seconds
        )
        self._output_frames_submitted = 0
        self._output_frames_dropped = 0

        # ---- Playback timeline ---------------------------------------------
        self._playback_start_monotonic: Optional[float] = None
        self._playback_samples_consumed: int = 0
        self._playback_lock = threading.Lock()

        # ---- Timing / drift ------------------------------------------------
        self._timing_stats: dict = {}

        # ---- Lifecycle -----------------------------------------------------
        self._started: bool = False
        self._shutdown: bool = False

        atexit.register(self.shutdown)

    # ------------------------------------------------------------------
    # WebSocket connection to the audio sidecar
    # ------------------------------------------------------------------

    def _connect_sidecar(self) -> bool:
        """Connect to the audio sidecar WebSocket and complete the hello."""
        with self._ws_lock:
            if self._ws is not None and self._ws.is_connected():
                self._ws_connected = True
                return True
            try:
                self._ws = WebSocketClient(
                    f"ws://{self._sidecar_host}:{self._sidecar_port}/",
                    on_message=self._on_ws_message,
                    on_open=self._on_ws_open,
                    on_close=self._on_ws_close,
                    timeout=5.0,
                )
                self._ws.connect()
                self._ws_connected = self._ws.is_connected()
                return self._ws_connected
            except (OSError, WebSocketError) as exc:
                logger.warning(
                    "could not connect to audio sidecar at %s:%s: %s",
                    self._sidecar_host, self._sidecar_port, exc,
                )
                self._ws = None
                self._ws_connected = False
                return False

    def _ensure_sidecar(self) -> bool:
        """Ensure the WebSocket connection to the sidecar is open."""
        with self._ws_lock:
            if self._ws is not None and self._ws.is_connected():
                self._ws_connected = True
                return True
            return self._connect_sidecar()

    def _send_control(self, payload: dict, timeout: float = 5.0) -> Optional[dict]:
        """Send a JSON control frame to the sidecar and wait for the reply.

        Returns the reply dict, or None on failure.
        """
        if not self._ensure_sidecar():
            return None
        request_id = str(uuid.uuid4().hex[:12])
        payload["request_id"] = request_id
        event = threading.Event()
        result_holder: list[Optional[dict]] = [None]
        with self._ws_lock:
            self._pending_requests[request_id] = (event, result_holder)
        try:
            assert self._ws is not None
            self._ws.send_text(json.dumps(payload))
            if not event.wait(timeout):
                logger.warning("sidecar request %s timed out", request_id)
                return None
            return result_holder[0]
        finally:
            with self._ws_lock:
                self._pending_requests.pop(request_id, None)

    def _on_ws_open(self) -> None:
        with self._ws_lock:
            self._ws_connected = True
        # Send hello.
        self._send_control(
            {"type": "hello", "protocol_version": PROTOCOL_VERSION},
            timeout=5.0,
        )

    def _on_ws_close(self) -> None:
        with self._ws_lock:
            self._ws_connected = False
        # Fail pending requests.
        with self._ws_lock:
            pending = dict(self._pending_requests)
            self._pending_requests.clear()
        for event, result_holder in pending.values():
            result_holder[0] = None
            event.set()
        logger.warning("audio sidecar WebSocket connection closed")

    def _on_ws_message(self, data: bytes, is_binary: bool) -> None:
        """Dispatch incoming WebSocket messages from the sidecar."""
        if is_binary:
            # Captured PCM frame from the sidecar microphone.
            self._handle_capture_frame(data)
        else:
            try:
                msg = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                logger.warning("received invalid JSON from sidecar")
                return
            mtype = msg.get("type")
            request_id = msg.get("request_id")
            if request_id:
                with self._ws_lock:
                    entry = self._pending_requests.pop(request_id, None)
                if entry:
                    event, result_holder = entry
                    result_holder[0] = msg
                    event.set()
                return
            # Unsolicited notifications.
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
                logger.info("playback started session=%s", self._playback_session_id)
            elif mtype == "playback.stopped":
                self._playback_session_id = None
                logger.info("playback stopped")
            elif mtype == "playback.done":
                pid = msg.get("playback_id")
                logger.info("playback done playback_id=%s", pid)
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
                len(frame.data) / (frame.sample_width * frame.channels)
                / frame.sample_rate
            )
            while (
                self._capture_buffer_total_seconds > self._max_reference_seconds
                and len(self._capture_buffer) > 1
            ):
                old = self._capture_buffer.popleft()
                self._capture_buffer_total_seconds -= (
                    len(old.data)
                    / (old.sample_width * old.channels)
                    / old.sample_rate
                )
                self._capture_frames_dropped += 1
        with self._capture_condition:
            self._capture_condition.notify_all()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, mode: str = SessionMode.EXCLUSIVE) -> None:
        """Initialise the audio engine and connect to the audio sidecar.

        Idempotent — calling start() again with the same mode is a no-op.
        Connects to the sidecar WebSocket but does not open capture or
        playback streams until reserve_mic() / reserve_tts() is called.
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

        # Connect to the sidecar (best-effort; may retry later).
        self._ensure_sidecar()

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

            # Release logical sessions via the sidecar.
            if self._capture_session_id is not None:
                try:
                    self._send_control(
                        {"type": "capture.stop"}, timeout=2.0
                    )
                except Exception:
                    pass
                self._capture_session_id = None
            if self._playback_session_id is not None:
                try:
                    self._send_control(
                        {"type": "playback.stop"}, timeout=2.0
                    )
                except Exception:
                    pass
                self._playback_session_id = None

            # Close WebSocket.
            with self._ws_lock:
                if self._ws is not None:
                    try:
                        self._ws.close()
                    except Exception:
                        pass
                    self._ws = None
                self._ws_connected = False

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
        """Return True when the WebSocket connection to the sidecar is open."""
        with self._ws_lock:
            return self._ws is not None and self._ws.is_connected()

    # ------------------------------------------------------------------
    # Logical microphone ownership
    # ------------------------------------------------------------------

    def reserve_mic(self, thread_id: Optional[int] = None) -> bool:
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
                "client_id": str(thread_id),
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
            logger.warning(
                "audio sidecar unreachable; mic reserved logically but physical "
                "device not opened"
            )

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
                "client_id": str(thread_id),
                "sample_rate": self._sample_rate,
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
                len(frame.data) / (frame.sample_width * frame.channels)
                / frame.sample_rate
            )
            while (
                self._capture_buffer_total_seconds > self._max_reference_seconds
                and len(self._capture_buffer) > 1
            ):
                old = self._capture_buffer.popleft()
                self._capture_buffer_total_seconds -= (
                    len(old.data)
                    / (old.sample_width * old.channels)
                    / old.sample_rate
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
            return self._capture_buffer.popleft()

    def clear_capture_buffer(self) -> None:
        with self._capture_buffer_lock:
            self._capture_buffer.clear()
            self._capture_buffer_total_seconds = 0.0

    def capture_stats(self) -> dict:
        with self._capture_buffer_lock:
            return {
                "capture_frames_received": self._capture_frames_received,
                "capture_frames_dropped": self._capture_frames_dropped,
                "capture_buffer_frames": len(self._capture_buffer),
                "capture_session_id": self._capture_session_id,
            }

    # ------------------------------------------------------------------
    # Playback data submission (main process -> sidecar -> speaker)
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

        Returns a frame sequence number, or -1 if the sidecar is unavailable.
        """
        if not self._ensure_sidecar():
            return -1
        try:
            assert self._ws is not None
            self._ws.send_binary(data)
            with self._playback_lock:
                self._playback_samples_consumed += len(data) // (sample_width * channels)
            return self._playback_samples_consumed
        except Exception as exc:
            logger.warning("failed to submit playback PCM to sidecar: %s", exc)
            return -1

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

    def get_playback_position_monotonic(self) -> Optional[float]:
        with self._playback_lock:
            if self._playback_start_monotonic is None:
                return None
            frames_consumed = self._playback_samples_consumed
            duration_seconds = (
                frames_consumed / self._sample_rate if self._sample_rate > 0 else 0.0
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
                "sidecar_connected": self.sidecar_connected(),
                "capture_session_id": self._capture_session_id,
                "playback_session_id": self._playback_session_id,
                "sample_rate": self._sample_rate,
                "frames_per_buffer": self._frames_per_buffer,
            }

    def get_timing_status(self) -> dict:
        with self._lock:
            return {"drift": self.timing_stats()}

    def mic_capture_stats(self) -> dict:
        return self.capture_stats()
