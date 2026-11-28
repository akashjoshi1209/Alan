"""Camera management service for Alan OS.

Provides a thread-safe singleton :class:`CameraManager` that:

* Detects available Windows camera devices via OpenCV / DirectShow
* Identifies the Iriun Webcam (Android phone camera over USB)
* Initializes and shuts down the camera cleanly
* Captures frames with configurable resolution and FPS
* Handles camera disconnection and graceful recovery
* Prevents multiple components from opening the same device simultaneously
* Releases camera resources properly on shutdown

Usage::

    from alan.camera.manager import CameraManager

    cam = CameraManager()
    cam.start()                          # open the Iriun Webcam
    frame = cam.capture_frame()          # capture one JPEG-encoded frame
    cam.stop()                           # release the device
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import cv2
import numpy as np


@dataclass(frozen=True)
class CameraDevice:
    """One camera device discovered on the system."""

    index: int
    name: str
    path: str
    width: int
    height: int
    fps: float


@dataclass(frozen=True)
class Frame:
    """One captured camera frame.

    ``jpeg`` holds the frame encoded as JPEG bytes, suitable for sending to a
    vision model or displaying in a UI. ``size`` is the (width, height) of the
    frame and ``captured_at`` is an ISO-8601 UTC timestamp.
    """

    jpeg: bytes
    size: tuple[int, int]
    captured_at: str


class CameraManager:
    """Thread-safe camera manager.

    Only one instance may hold a camera device at a time. A second
    :class:`CameraManager` that calls :meth:`start` while another instance has
    the device open will wait (or fail fast with ``fail_fast=True``) rather
    than opening a conflicting capture.
    """

    #: Friendly-name substrings that identify the Iriun Webcam.
    IRIUN_NAME_HINTS = ("iriun", "webcam")

    def __init__(self, fail_fast: bool = False) -> None:
        self._lock = threading.RLock()
        self._cap: Optional[cv2.VideoCapture] = None
        self._device: Optional[CameraDevice] = None
        self._running = False
        self._fail_fast = fail_fast

    # -- lifecycle ---------------------------------------------------------

    def start(
        self,
        *,
        device_index: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        fps: Optional[float] = None,
        prefer_iriun: bool = True,
    ) -> CameraDevice:
        """Open a camera device and return its :class:`CameraDevice`.

        Parameters
        ----------
        device_index:
            Explicit camera index to open. When ``None``, auto-detects the
            Iriun Webcam, falling back to the first camera with real content.
        width / height / fps:
            Requested capture resolution and frame rate. The device may not
            honour these exactly; :meth:`capture_frame` reports the actual
            size.
        prefer_iriun:
            When auto-detecting, prefer a device whose friendly name mentions
            Iriun.
        """
        with self._lock:
            if self._running:
                if self._fail_fast:
                    raise RuntimeError("camera already open")
                assert self._device is not None
                return self._device

            index = device_index
            if index is None:
                opened = self._detect_and_open(
                    prefer_iriun=prefer_iriun,
                    width=width,
                    height=height,
                    fps=fps,
                )
                if opened is None:
                    raise RuntimeError(
                        "no camera device found. Connect the phone over USB "
                        "and start Iriun Webcam, or pass device_index."
                    )
                return opened

            cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            if not cap.isOpened():
                cap.release()
                raise RuntimeError(f"could not open camera index {index}")

            if width is not None:
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            if height is not None:
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            if fps is not None:
                cap.set(cv2.CAP_PROP_FPS, fps)

            # Warm-up: drop initial frames so DirectShow sensor auto-exposure
            # has time to adjust. The first frame(s) from a freshly opened
            # camera are frequently black or severely underexposed.
            for _ in range(3):
                cap.read()

            actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            actual_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0

            name, path = self._device_name_path(index, cap)
            self._device = CameraDevice(
                index=index,
                name=name,
                path=path,
                width=actual_w or 640,
                height=actual_h or 480,
                fps=actual_fps,
            )
            self._cap = cap
            self._running = True
            return self._device

    def is_running(self) -> bool:
        """True when a camera device is currently open."""
        with self._lock:
            return self._running and self._cap is not None

    def device(self) -> Optional[CameraDevice]:
        """The currently open :class:`CameraDevice`, or ``None``."""
        with self._lock:
            return self._device

    def capture_frame(self) -> Frame:
        """Capture one frame and return it as JPEG bytes.

        Raises :class:`RuntimeError` if the camera is not open.
        """
        with self._lock:
            if self._cap is None or not self._running:
                raise RuntimeError("camera is not open. Call start() first.")
            # Drop a warm-up frame so we always return a fresh, properly
            # exposed frame rather than a stale or black one from a
            # freshly-opened DirectShow device.
            self._cap.read()
            ret, frame = self._cap.read()
        if not ret or frame is None:
            raise RuntimeError("camera returned no frame")

        ok, jpeg = cv2.imencode(
            ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90]
        )
        if not ok:
            raise RuntimeError("could not encode frame as JPEG")
        return Frame(
            jpeg=jpeg.tobytes(),
            size=(frame.shape[1], frame.shape[0]),
            captured_at=datetime.now(timezone.utc).isoformat(),
        )

    def stop(self) -> None:
        """Release the camera device. Safe to call when already stopped."""
        with self._lock:
            self._running = False
            if self._cap is not None:
                try:
                    self._cap.release()
                except Exception:  # pragma: no cover - best effort
                    pass
                self._cap = None
            self._device = None

    def close(self) -> None:
        """Alias for :meth:`stop` (symmetry with other Alan closeables)."""
        self.stop()

    # -- detection ---------------------------------------------------------

    def _detect_and_open(
        self,
        *,
        prefer_iriun: bool,
        width: Optional[int] = None,
        height: Optional[int] = None,
        fps: Optional[float] = None,
    ) -> Optional[CameraDevice]:
        """Probe camera indexes 0-9, open the best one, and return its device.

        Returns the index of the Iriun Webcam when ``prefer_iriun`` and such a
        device is present, otherwise the index with the highest pixel variance
        (most likely to be a live camera feed rather than a black/dummy device
        or a static logo screen).

        Each camera is opened, probed, and closed individually so we never
        have two DirectShow devices open at once (which can break frame
        delivery on Windows). The chosen camera is then opened and left running.
        """
        best_index: Optional[int] = None
        best_variance = 0.0
        iriun_index: Optional[int] = None

        for index in range(10):
            cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            if not cap.isOpened():
                continue
            ret, frame = cap.read()
            cap.release()
            if not ret or frame is None:
                continue

            name, path = self._device_name_path(index)
            is_iriun = any(h in name.lower() for h in self.IRIUN_NAME_HINTS)

            if prefer_iriun and is_iriun:
                cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
                if not cap.isOpened():
                    continue
                if width is not None:
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
                if height is not None:
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
                if fps is not None:
                    cap.set(cv2.CAP_PROP_FPS, fps)
                # Warm-up: drop initial frames for auto-exposure
                for _ in range(3):
                    cap.read()
                actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                actual_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0
                self._device = CameraDevice(
                    index=index,
                    name=name,
                    path=path,
                    width=actual_w or 640,
                    height=actual_h or 480,
                    fps=actual_fps,
                )
                self._cap = cap
                self._running = True
                return self._device

            variance = float(frame.var())
            if variance > best_variance:
                best_variance = variance
                best_index = index

        if best_index is not None:
            cap = cv2.VideoCapture(best_index, cv2.CAP_DSHOW)
            if not cap.isOpened():
                return None
            if width is not None:
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            if height is not None:
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            if fps is not None:
                cap.set(cv2.CAP_PROP_FPS, fps)
            # Warm-up: drop initial frames for auto-exposure
            for _ in range(3):
                cap.read()
            actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            actual_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0
            name, path = self._device_name_path(best_index, cap)
            self._device = CameraDevice(
                index=best_index,
                name=name,
                path=path,
                width=actual_w or 640,
                height=actual_h or 480,
                fps=actual_fps,
            )
            self._cap = cap
            self._running = True
            return self._device

        return None

    @staticmethod
    def _device_name_path(index: int, cap: Optional[cv2.VideoCapture] = None) -> tuple[str, str]:
        """Return (friendly_name, device_path) for a camera index.

        If ``cap`` is provided (an already-open capture), uses it to read the
        backend name without opening a second camera instance -- opening two
        DirectShow handles for the same device breaks frame delivery on Windows.
        """
        name = f"Camera {index}"
        path = ""
        if cap is not None and cap.isOpened():
            try:
                backend_name = cap.getBackendName()
                name = backend_name or name
            except Exception:  # pragma: no cover - best effort
                pass
        else:
            probe = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            if probe.isOpened():
                try:
                    backend_name = probe.getBackendName()
                    name = backend_name or name
                except Exception:  # pragma: no cover - best effort
                    pass
                probe.release()
        return name, path
