"""Vision tools for Alan OS.

Registers camera and vision capabilities as ordinary tools behind the
permission gate:

* ``camera.capture_frame`` — grab one frame from PhoneCam over Wi-Fi (or the
  Iriun Webcam / auto-detected camera) and return it as a base64 JPEG data URI plus a
  timestamp. Risk: SAFE (read-only observation).
* ``vision.analyze`` — capture a frame and send it to a vision-capable model
  for analysis. Returns a structured description of what the model sees.
  Risk: LOW_RISK (sends image data to a model; local by default).
* ``camera.start`` / ``camera.stop`` — open/release the camera device for
  live preview. The preview path is independent of model inference: preview
  frames are captured at the UI refresh rate without sending anything to an
  LLM.

These are the integration points the planner hooks into when a user asks
"Alan, what am I holding?", "Describe my surroundings", etc.
"""

from __future__ import annotations

import base64
import threading
import time
from dataclasses import asdict
from typing import Any, Optional, Sequence

from ..camera.manager import CameraManager, Frame
from ..core.events import EventBus, Events
from ..interfaces.model import ModelCategory, ModelProvider
from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec
from ..models.router import ModelRouter, NoModelAvailable, RoutingRequest
from ..vision.engine import DEFAULT_ANALYSIS_PROMPT, VisionConfig, VisionEngine


class VisionTools(ToolProvider):
    """Camera + vision capabilities for Alan.

    Holds a single :class:`CameraManager` and :class:`VisionEngine` so the
    preview UI and the analysis path never open the camera twice.

    Live preview maintains a frame buffer updated by a background capture
    thread at a target FPS. The buffer is independent of vision-model
    inference: the UI reads from the buffer for display, while
    ``vision.analyze`` captures a fresh frame on demand for model analysis.
    """

    name = "vision"

    def __init__(
        self,
        router: ModelRouter,
        bus: EventBus,
        *,
        camera_index: Optional[int] = None,
        camera_urls: Sequence[str] = (),
        width: int = 1280,
        height: int = 720,
        fps: float = 15.0,
        prefer_provider: Optional[str] = None,
        prefer_model: Optional[str] = None,
        sample_interval_seconds: float = 0.0,
        min_sample_gap_seconds: float = 5.0,
        keep_frames: bool = False,
        timeout_seconds: float = 60.0,
    ) -> None:
        self.router = router
        self.bus = bus
        self._camera_urls = tuple(camera_urls)
        self._camera = CameraManager()
        self._vision = VisionEngine(
            router,
            bus,
            camera=self._camera,
            config=VisionConfig(
                camera_index=camera_index,
                camera_urls=self._camera_urls,
                width=width,
                height=height,
                fps=fps,
                prefer_provider=prefer_provider,
                prefer_model=prefer_model,
                sample_interval_seconds=sample_interval_seconds,
                min_sample_gap_seconds=min_sample_gap_seconds,
                timeout_seconds=timeout_seconds,
                keep_frames=keep_frames,
            ),
        )
        self._started = False

        # Live preview frame buffer (read by UI, written by capture thread).
        self._preview_lock = threading.RLock()
        self._latest_frame: Optional[tuple[bytes, str, tuple[int, int]]] = None
        self._preview_active = False
        self._preview_thread: Optional[threading.Thread] = None
        self._preview_stop = threading.Event()
        self._preview_fps = fps

    # -- ToolProvider ------------------------------------------------------

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="camera.capture_frame",
                description="Capture one frame from the camera (PhoneCam over Wi-Fi, Iriun Webcam, or auto-detected device) and return it as a base64 JPEG data URI with a timestamp.",
                executor=self._capture_frame,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision", "read"),
            ),
            ToolSpec(
                name="vision.analyze",
                description="Capture a frame from the camera (PhoneCam or webcam) and send it to a vision-capable model for analysis. Returns a description of what the model sees.",
                executor=self._analyze,
                # The tool-registry ceiling must match the VLM budget. A shorter
                # default here reports a timeout while the provider is still
                # working through a cold CPU load.
                timeout=self._vision.config.timeout_seconds,
                risk=RiskLevel.LOW_RISK,
                input_schema={
                    "type": "object",
                    "properties": {
                        "prompt": {
                            "type": "string",
                            "description": "What to ask the vision model about the image.",
                            "default": DEFAULT_ANALYSIS_PROMPT,
                        }
                    },
                    "additionalProperties": False,
                },
                tags=("camera", "vision", "analyze"),
            ),
            ToolSpec(
                name="camera.start",
                description="Open the camera device and begin the live preview.",
                executor=self._start_camera,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision"),
            ),
            ToolSpec(
                name="camera.stop",
                description="Release the camera device and stop the live preview.",
                executor=self._stop_camera,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision"),
            ),
            ToolSpec(
                name="camera.status",
                description="Report whether the camera is active and which device is open.",
                executor=self._camera_status,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision"),
            ),
            ToolSpec(
                name="camera.preview_frame",
                description="Return the latest live preview frame as a base64 JPEG data URI, or null if preview is not active.",
                executor=self._preview_frame,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision"),
            ),
            ToolSpec(
                name="camera.preview_start",
                description="Start the live preview capture thread.",
                executor=self._preview_start,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision"),
            ),
            ToolSpec(
                name="camera.preview_stop",
                description="Stop the live preview capture thread.",
                executor=self._preview_stop_tool,
                risk=RiskLevel.SAFE,
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                tags=("camera", "vision"),
            ),
        ]

    def available(self) -> tuple[bool, str]:
        """Vision tools are available when a camera can produce a frame."""
        try:
            self._camera.start(device_index=None, prefer_iriun=True, urls=self._camera_urls)
            if self._camera_urls:
                # HTTP sources open instantly; prove at least one phone is
                # actually streaming before reporting vision as available.
                self._camera.capture_frame()
            return True, "ready"
        except Exception as exc:  # noqa: BLE001
            return False, f"no camera available: {exc}"
        finally:
            try:
                self._camera.stop()
            except Exception:  # pragma: no cover - cleanup must not mask result
                pass

    # -- tool executors ----------------------------------------------------

    def _start_camera(self) -> dict[str, Any]:
        """Open the camera device."""
        if not self._started:
            self._vision.start()
            self._started = True
        device = self._vision.status().get("camera")
        return {
            "ok": True,
            "camera": device,
            "running": self._vision.is_camera_active(),
        }

    def _stop_camera(self) -> dict[str, Any]:
        """Release the camera device and stop preview."""
        self._preview_stop_tool()
        self._vision.stop()
        # VisionEngine doesn't own the camera (VisionTools does), so stop it here too.
        self._camera.stop()
        self._started = False
        return {"ok": True, "camera": None, "running": False}

    def _camera_status(self) -> dict[str, Any]:
        return self._vision.status()

    def _capture_frame(self) -> dict[str, Any]:
        """Capture one frame and return JPEG data URI + timestamp."""
        if not self._vision.is_camera_active():
            self._vision.start()
        frame = self._camera.capture_frame()
        b64 = base64.b64encode(frame.jpeg).decode("ascii")
        return {
            "ok": True,
            "data_uri": f"data:image/jpeg;base64,{b64}",
            "timestamp": frame.captured_at,
            "size": list(frame.size),
            "camera": self._camera.device().name if self._camera.device() else "unknown",
        }

    def _analyze(self, prompt: str = DEFAULT_ANALYSIS_PROMPT) -> dict[str, Any]:
        """Capture a frame and send it to a vision-capable model.

        Uses the latest preview buffer frame when available, so the preview
        keeps running during inference and there is no contention with the
        preview capture thread over the DirectShow device.
        """
        # Try the preview buffer first - no DirectShow contention
        with self._vision._preview_lock:
            if self._vision._latest_frame is not None:
                jpeg, ts, size = self._vision._latest_frame
                frame = Frame(jpeg=jpeg, size=size, captured_at=ts)
            else:
                frame = None

        if frame is None:
            # Fallback: capture a fresh frame if no preview buffer is available
            if not self._vision.is_camera_active():
                self._vision.start()
            frame = self._camera.capture_frame()

        observation = self._vision.analyze_frame(frame, prompt, mode="on_demand")
        return {
            "ok": True,
            "description": observation.description,
            "model": observation.model,
            "captured_at": observation.captured_at,
            "camera": observation.camera,
            "size": list(observation.size),
            "mode": observation.mode,
        }

    # -- live preview ------------------------------------------------------

    def _preview_start(self) -> dict[str, Any]:
        """Start the background preview capture thread."""
        with self._preview_lock:
            if self._preview_active:
                return {"ok": True, "running": True}
            if not self._vision.is_camera_active():
                self._vision.start()
            self._preview_stop.clear()
            self._preview_active = True
            self._preview_thread = threading.Thread(
                target=self._preview_loop, daemon=True, name="vision-preview"
            )
            self._preview_thread.start()
            return {"ok": True, "running": True}

    def _preview_stop_tool(self) -> dict[str, Any]:
        """Stop the background preview capture thread."""
        with self._preview_lock:
            self._preview_stop.set()
            self._preview_active = False
            if self._preview_thread is not None:
                self._preview_thread.join(timeout=3.0)
                self._preview_thread = None
            return {"ok": True, "running": False}

    def _preview_loop(self) -> None:
        """Continuously capture frames into the buffer at target FPS."""
        interval = 1.0 / max(self._preview_fps, 1.0)
        while not self._preview_stop.is_set():
            start = time.time()
            try:
                if not self._vision.is_camera_active():
                    self._vision.start()
                frame = self._camera.capture_frame()
                # Write to VisionEngine's shared buffer so look() can use it
                # without contending with the preview thread over DirectShow.
                with self._vision._preview_lock:
                    self._vision._latest_frame = (
                        frame.jpeg,
                        frame.captured_at,
                        frame.size,
                    )
            except Exception:  # pragma: no cover - preview degrades gracefully
                pass
            # Sleep for the remainder of the interval.
            elapsed = time.time() - start
            self._preview_stop.wait(max(0, interval - elapsed))

    def _preview_frame(self) -> dict[str, Any]:
        """Return the latest buffered preview frame, or null."""
        with self._vision._preview_lock:
            if self._vision._latest_frame is None:
                return {"ok": False, "error": "no preview frame available"}
            jpeg, ts, size = self._vision._latest_frame
        b64 = base64.b64encode(jpeg).decode("ascii")
        return {
            "ok": True,
            "data_uri": f"data:image/jpeg;base64,{b64}",
            "timestamp": ts,
            "size": list(size),
            "camera": self._camera.device().name if self._camera.device() else "unknown",
            "preview_active": self._preview_active,
        }

    def health_snapshot(self) -> dict[str, Any]:
        """Read-only vision state; never captures a frame or calls a model."""
        with self._preview_lock:
            preview_active = self._preview_active
            thread = self._preview_thread
            preview_thread_alive = bool(thread is not None and thread.is_alive())
        device = self._camera.device()
        return {
            "vision_running": self._vision.is_running(),
            "camera_active": self._camera.is_running(),
            "preview_active": preview_active,
            "preview_thread_alive": preview_thread_alive,
            "camera_index": device.index if device else None,
            "camera_name": device.name if device else None,
            "camera_urls": list(getattr(self, "_camera_urls", ())),
        }

    def close(self) -> None:
        self._preview_stop_tool()
        try:
            self._vision.stop()
        finally:
            # VisionEngine does not own the injected camera, so release the
            # CameraManager here rather than relying on process exit.
            self._camera.close()
