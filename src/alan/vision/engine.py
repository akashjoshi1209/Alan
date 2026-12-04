"""Alan Vision Engine — visual perception module.

Responsibilities:

* Receive frames from Camera Manager
* Process and resize frames appropriately
* Capture individual frames on demand
* Send selected frames to a vision-capable model via the model router
* Receive and structure visual analysis results
* Return observations to Alan's orchestrator
* Maintain timestamps and conversation context

Two operating modes:

A. ON-DEMAND VISION
   When the user asks Alan to look at something, capture a frame and analyze it.

B. CONTINUOUS AWARENESS
   When enabled, periodically analyze sampled frames and maintain updated
   visual context. Never sends every frame to the LLM — configurable sampling
   interval and duplicate suppression keep API costs and GPU usage bounded.
"""

from __future__ import annotations

import base64
import json
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import numpy as np

from ..camera.manager import CameraManager, Frame
from ..core.events import EventBus, Events
from ..interfaces.model import ModelCategory, ModelProvider
from ..models.router import ModelRouter, NoModelAvailable, RoutingRequest


#: A bounded prompt keeps the local CPU VLM's reasoning plus answer inside its
#: token budget. Open-ended "describe exactly" prompts can consume all output
#: tokens on thinking and leave an empty reply.
DEFAULT_ANALYSIS_PROMPT = "What do you see? Reply in one short sentence."

#: Door Watch must decide within seconds, not the generous on-demand ceiling.
#: The first image request on a cold Ollama vision path measured 5-23 s on this
#: CPU box, so the old 5 s ceiling discarded real crossings. Warm-up now loads
#: the image path before polling; this larger ceiling is only a safety bound,
#: and Door Watch drops decisions older than its own freshness limit.
DOOR_WATCH_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class VisionObservation:
    """One structured visual observation from Alan's vision engine."""

    #: ISO-8601 UTC timestamp of when the frame was captured.
    captured_at: str
    #: The model's description of what it saw.
    description: str
    #: Which model produced the description.
    model: str
    #: Whether this was an on-demand capture or part of continuous awareness.
    mode: str
    #: Camera device that produced the frame.
    camera: str
    #: Frame dimensions.
    size: tuple[int, int]
    #: Optional human-readable summary for the conversation.
    summary: str = ""


class VisionFailure(RuntimeError):
    """A bounded, categorised vision-path failure.

    ``category`` is one of the fixed values below. The message never contains
    image payloads or raw provider text, so it is safe for events and logs.
    """

    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


class VisionFailureCategory:
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    INVALID_IMAGE = "invalid_image"
    TIMEOUT = "timeout"
    PROVIDER_FAILURE = "provider_failure"
    MALFORMED_RESPONSE = "malformed_response"


#: Refuse implausible frame metadata before spending an API call on it.
_MAX_IMAGE_DIMENSION = 8192
#: Long base64-looking runs in a reply are treated as leaked image payloads.
_BASE64_RUN_RE = re.compile(r"\b[A-Za-z0-9+/]{200,}={0,2}\b")


@dataclass
class VisionConfig:
    """Configuration for the vision engine."""

    #: Camera device to use (None = auto-detect Iriun Webcam).
    camera_index: Optional[int] = None
    #: PhoneCam HTTP snapshot URLs. Non-empty means read the phones directly.
    camera_urls: tuple[str, ...] = ()
    #: Requested capture width.
    width: int = 1280
    #: Requested capture height.
    height: int = 720
    #: Requested capture FPS.
    fps: float = 15.0
    #: Vision-capable provider id to prefer (None = let router decide).
    prefer_provider: Optional[str] = None
    #: Legacy vision-capable model name to prefer (None = let router decide).
    prefer_model: Optional[str] = None
    #: Continuous awareness sampling interval in seconds (0 = disabled).
    sample_interval_seconds: float = 0.0
    #: Maximum seconds to wait for a vision model response.
    timeout_seconds: float = 60.0
    #: Minimum seconds between continuous-awareness samples to avoid
    #    duplicate analysis of near-identical frames.
    min_sample_gap_seconds: float = 5.0
    #: Whether to keep captured frames on disk (False = memory only).
    keep_frames: bool = False
    #: Refuse encoded frames larger than this. Bounded before base64 expansion
    #: so one bad frame cannot create an unbounded request body.
    max_image_bytes: int = 8 * 1024 * 1024
    #: Refuse unexpectedly long prose replies rather than storing a base64
    #: dump or a runaway provider response as an observation.
    max_response_chars: int = 20_000


class VisionEngine:
    """Alan's visual perception engine.

    Thread-safe. Camera access is serialized through a single
    :class:`CameraManager` instance so the preview UI and the analysis path
    never fight over the device.
    """

    def __init__(
        self,
        router: ModelRouter,
        bus: EventBus,
        *,
        config: Optional[VisionConfig] = None,
        camera: Optional[CameraManager] = None,
    ) -> None:
        self.router = router
        self.bus = bus
        self.config = config or VisionConfig()
        self._camera = camera or CameraManager()
        self._owns_camera = camera is None
        self._lock = threading.RLock()
        self._running = False
        self._sample_thread: Optional[threading.Thread] = None
        self._sample_stop = threading.Event()
        self._last_observation: Optional[VisionObservation] = None
        self._last_sample_time: float = 0.0
        # Live preview frame buffer (read by VisionEngine.look(), written by
        # VisionTools preview thread). Shared so analysis can use the latest
        # frame without contending with the preview thread over DirectShow.
        self._preview_lock = threading.RLock()
        self._latest_frame: Optional[tuple[bytes, str, tuple[int, int]]] = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Open the camera and (if configured) begin continuous awareness."""
        with self._lock:
            if self._running:
                return
            self._camera.start(
                device_index=self.config.camera_index,
                width=self.config.width,
                height=self.config.height,
                fps=self.config.fps,
                urls=self.config.camera_urls,
                prefer_iriun=True,
            )
            self._running = True
            if self.config.sample_interval_seconds > 0:
                self._start_sampling()

    def stop(self) -> None:
        """Stop continuous awareness and release the camera."""
        with self._lock:
            self._stop_sampling()
            if self._owns_camera:
                self._camera.stop()
            self._running = False

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def is_camera_active(self) -> bool:
        """True when the camera device is currently open."""
        with self._lock:
            return self._camera.is_running()

    # -- on-demand vision --------------------------------------------------

    def look(self, prompt: str = DEFAULT_ANALYSIS_PROMPT) -> VisionObservation:
        """Capture one frame and analyze it with a vision-capable model.

        This is the on-demand vision path. Blocks until the model returns a
        description, then records the observation on the event bus.

        The frame is taken from the live preview buffer when available, so the
        preview keeps running during inference and there is no contention with
        the preview capture thread over the DirectShow device.
        """
        frame = self._acquire_frame()
        observation = self._analyze_frame(frame, prompt, mode="on_demand")
        with self._lock:
            self._last_observation = observation
        self.bus.emit(
            Events.TOOL_FINISHED,
            trace_id=None,
            agent="vision",
            tool="vision.look",
            ok=True,
            description=observation.description[:200],
            captured_at=observation.captured_at,
        )
        return observation

    def analyze_frame(
        self,
        frame: Frame,
        prompt: str,
        *,
        mode: str = "on_demand",
        prefer_provider: Optional[str] = None,
    ) -> VisionObservation:
        """Public wrapper around :meth:`_analyze_frame` for external callers.

        Allows VisionTools to analyze a frame captured from the preview buffer
        without contending with the preview thread over the camera device.
        A caller can prefer a different vision provider for one bounded mode,
        e.g. Door Watch's low-latency endpoint.
        """
        return self._analyze_frame(
            frame, prompt, mode=mode, prefer_provider=prefer_provider
        )

    def _acquire_frame(self) -> Frame:
        """Get a frame for analysis.

        Prefers the latest preview buffer frame (already captured by the
        preview thread, no DirectShow contention). Falls back to capturing a
        fresh frame if no preview buffer is available.
        """
        # Try the preview buffer first - no camera read needed, no contention
        with self._preview_lock:
            if self._latest_frame is not None:
                jpeg, ts, size = self._latest_frame
                return Frame(jpeg=jpeg, size=size, captured_at=ts)

        # Fallback: capture a fresh frame (e.g. preview not running)
        if not self._camera.is_running():
            self._camera.start(
                device_index=self.config.camera_index,
                width=self.config.width,
                height=self.config.height,
                fps=self.config.fps,
                urls=self.config.camera_urls,
                prefer_iriun=True,
            )
        return self._camera.capture_frame()

    def last_observation(self) -> Optional[VisionObservation]:
        """The most recent vision observation, or None."""
        with self._lock:
            return self._last_observation

    def cached_http_frame(self, url: str) -> Optional[np.ndarray]:
        """Return a fresh cached frame for one PhoneCam URL, when available.

        Door Watch uses this instead of opening another HTTP connection to the
        Samsung phone. If the camera is not an HTTP source or the cache is
        stale, the caller falls back to its bounded direct snapshot fetch.
        """
        return self._camera.cached_http_frame(url)

    # -- continuous awareness ----------------------------------------------

    def _start_sampling(self) -> None:
        """Begin the background continuous-awareness sampling loop."""
        self._sample_stop.clear()
        self._sample_thread = threading.Thread(
            target=self._sampling_loop, daemon=True, name="vision-sampler"
        )
        self._sample_thread.start()

    def _stop_sampling(self) -> None:
        """Signal the sampling loop to stop and wait for it to exit."""
        self._sample_stop.set()
        if self._sample_thread is not None:
            self._sample_thread.join(timeout=5.0)
            self._sample_thread = None

    def _sampling_loop(self) -> None:
        """Periodically capture and analyze a sampled frame.

        Never analyzes faster than ``min_sample_gap_seconds`` and never sends
        every frame to the LLM — only one sampled frame per interval.
        """
        interval = self.config.sample_interval_seconds
        min_gap = self.config.min_sample_gap_seconds
        while not self._sample_stop.is_set():
            # Wait for the next sample time, checking the stop flag often.
            deadline = time.time() + interval
            while not self._sample_stop.is_set() and time.time() < deadline:
                self._sample_stop.wait(0.2)
            if self._sample_stop.is_set():
                break

            # Enforce a minimum gap between samples.
            now = time.time()
            if now - self._last_sample_time < min_gap:
                continue

            try:
                with self._lock:
                    if not self._camera.is_running():
                        self._camera.start(
                            device_index=self.config.camera_index,
                            width=self.config.width,
                            height=self.config.height,
                            fps=self.config.fps,
                            urls=self.config.camera_urls,
                            prefer_iriun=True,
                        )
                    frame = self._camera.capture_frame()
                observation = self._analyze_frame(
                    frame,
                    "Describe what is happening in this scene. Be concise.",
                    mode="continuous",
                )
                with self._lock:
                    self._last_observation = observation
                    self._last_sample_time = time.time()
                self.bus.emit(
                    Events.TOOL_FINISHED,
                    trace_id=None,
                    agent="vision",
                    tool="vision.watch",
                    ok=True,
                    description=observation.description[:200],
                    captured_at=observation.captured_at,
                )
            except Exception as exc:  # pragma: no cover - sampling degrades
                self.bus.emit(
                    Events.TOOL_FAILED,
                    trace_id=None,
                    agent="vision",
                    tool="vision.watch",
                    ok=False,
                    error=str(exc)[:200],
                )

    # -- analysis ----------------------------------------------------------

    def _analyze_frame(
        self,
        frame: Frame,
        prompt: str,
        *,
        mode: str,
        prefer_provider: Optional[str] = None,
    ) -> VisionObservation:
        """Send a frame to a vision-capable model and return an observation.

        The router call is bounded by ``VisionConfig.timeout_seconds``, with a
        tighter ceiling for Door Watch so a stuck VLM cannot stall greetings.
        A late provider result is discarded by the worker thread and can never
        become an observation. All failures carry a fixed category instead of a
        free-form string; none of them include image payloads.
        """
        self._validate_frame(frame)
        data_uri = self._frame_to_data_uri(frame)
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            }
        ]

        # Prefer the dedicated VLM endpoint over a legacy exact-model hint. Both
        # are provider ids from RoutingRequest's point of view, so a configured
        # "provider:model" value still works as before.
        prefer = (
            prefer_provider
            if prefer_provider is not None
            else (self.config.prefer_provider or self.config.prefer_model)
        )
        request = RoutingRequest(
            category=ModelCategory.VISION,
            local_only=False,
            prefer=prefer or "",
        )
        timeout = self.config.timeout_seconds
        if mode == "door_watch":
            timeout = min(timeout, DOOR_WATCH_TIMEOUT_SECONDS)
        try:
            reply, provider, _meta = self._invoke_with_timeout(
                lambda: self.router.complete(
                    messages, system=None, request=request, agent="vision"
                ),
                timeout,
            )
        except VisionFailure:
            raise
        except NoModelAvailable as exc:
            # No candidates means capability gating found no explicit VISION
            # provider; attempted providers mean every eligible provider failed.
            attempts = list(getattr(self.router, "attempts", ()) or ())
            category = (
                VisionFailureCategory.PROVIDER_FAILURE
                if attempts
                else VisionFailureCategory.UNSUPPORTED_CAPABILITY
            )
            raise VisionFailure(
                category, f"vision request failed: {category}"
            ) from exc
        except Exception as exc:
            raise VisionFailure(
                VisionFailureCategory.PROVIDER_FAILURE,
                "vision request failed: provider_failure",
            ) from exc

        description = self._validate_description(reply)
        camera = self._camera.device()
        return VisionObservation(
            captured_at=frame.captured_at,
            description=description,
            model=provider.describe(),
            mode=mode,
            camera=camera.name if camera else "unknown",
            size=frame.size,
            summary=description.split("\n")[0][:120],
        )

    def _validate_frame(self, frame: Frame) -> None:
        """Reject invalid or implausible frames before any provider call."""
        category = VisionFailureCategory.INVALID_IMAGE
        payload = getattr(frame, "jpeg", None)
        if not isinstance(payload, bytes) or not payload:
            raise VisionFailure(category, "vision request failed: invalid_image")
        if not payload.startswith(b"\xff\xd8\xff"):
            raise VisionFailure(category, "vision request failed: invalid_image")
        if len(payload) > self.config.max_image_bytes:
            raise VisionFailure(category, "vision request failed: invalid_image")
        size = getattr(frame, "size", ())
        if not (
            isinstance(size, tuple)
            and len(size) == 2
            and all(
                isinstance(value, int)
                and not isinstance(value, bool)
                and 0 < value <= _MAX_IMAGE_DIMENSION
                for value in size
            )
        ):
            raise VisionFailure(category, "vision request failed: invalid_image")

    def _validate_description(self, reply: object) -> str:
        """Validate untrusted provider output as plain prose only.

        Vision output is never parsed into structural identifiers, resource
        ids, class names or display associations. A structured/base64-looking
        reply is rejected as malformed rather than promoted into an observation.
        """
        category = VisionFailureCategory.MALFORMED_RESPONSE
        if not isinstance(reply, str):
            raise VisionFailure(category, "vision request failed: malformed_response")
        description = reply.strip()
        if not description or len(description) > self.config.max_response_chars:
            raise VisionFailure(category, "vision request failed: malformed_response")
        # Structured replies are allowed here: the camera engine returns
        # untrusted text and the caller (for example phone grounding) owns its
        # own strict parser. What is never allowed is an image payload echoed
        # back into an observation.
        if "data:image/" in description.lower():
            raise VisionFailure(category, "vision request failed: malformed_response")
        if _BASE64_RUN_RE.search(description):
            raise VisionFailure(category, "vision request failed: malformed_response")
        return description

    def _invoke_with_timeout(self, operation: Callable[[], Any], timeout: float) -> Any:
        """Run one provider operation with a hard wall-clock ceiling.

        The provider thread is a daemon and its late result is discarded; the
        caller cannot observe work that finished after the deadline.
        """
        result: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def runner() -> None:
            try:
                result.put((True, operation()))
            except Exception as exc:  # noqa: BLE001 - re-raised on the caller
                result.put((False, exc))

        thread = threading.Thread(
            target=runner, daemon=True, name="vision-provider"
        )
        thread.start()
        try:
            ok, value = result.get(timeout=max(0.001, float(timeout)))
        except queue.Empty as exc:
            raise VisionFailure(
                VisionFailureCategory.TIMEOUT, "vision request failed: timeout"
            ) from exc
        if not ok:
            if isinstance(value, BaseException):
                raise value
            raise VisionFailure(
                VisionFailureCategory.PROVIDER_FAILURE,
                "vision request failed: provider_failure",
            )
        return value

    @staticmethod
    def _frame_to_data_uri(frame: Frame) -> str:
        """Encode a validated JPEG frame as a base64 data URI."""
        b64 = base64.b64encode(frame.jpeg).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"

    # -- status ------------------------------------------------------------

    def status(self) -> dict:
        """Return a status dict for ``alan doctor`` / diagnostics."""
        with self._lock:
            device = self._camera.device()
            return {
                "running": self._running,
                "camera_active": self._camera.is_running(),
                "camera": device.name if device else None,
                "camera_urls": list(self.config.camera_urls),
                "continuous_awareness": self.config.sample_interval_seconds > 0,
                "sample_interval_seconds": self.config.sample_interval_seconds,
                "last_observation": (
                    {
                        "captured_at": self._last_observation.captured_at,
                        "model": self._last_observation.model,
                        "summary": self._last_observation.summary,
                    }
                    if self._last_observation
                    else None
                ),
            }
