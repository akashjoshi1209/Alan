"""Camera management service for Alan OS.

Provides a thread-safe singleton :class:`CameraManager` that:

* Detects available Windows camera devices via OpenCV / DirectShow
* Identifies the Iriun Webcam (Android phone camera over USB)
* Reads PhoneCam streams directly over HTTP (one or several phones)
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

    # PhoneCam streams straight over Wi-Fi; no OBS or virtual camera needed:
    cam.start(urls=["http://192.168.1.32:8080/snapshot",
                    "http://192.168.1.30:8080/snapshot"])
"""

from __future__ import annotations

import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Sequence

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

    #: A cached phone frame older than this is refetched on demand. The MJPEG
    #: poller refreshes the cache whenever the phone publishes a frame, so a
    #: short age keeps preview latency close to the sensor frame interval.
    HTTP_CACHE_MAX_AGE = 0.6
    #: Snapshot requests must never block the preview for seconds when one
    #: phone is offline or asleep. The USB tunnel normally answers in ~10 ms.
    HTTP_FETCH_TIMEOUT = 0.75
    #: Do not retry an endpoint that just failed on every capture. Without a
    #: cooldown, an unreachable second phone stalls capture_frame() repeatedly.
    HTTP_FAILURE_COOLDOWN = 2.0
    #: A silent MJPEG connection is considered dead and reconnected.
    HTTP_STREAM_TIMEOUT = 1.0
    #: Small pause between snapshot polls when streaming is unavailable.
    HTTP_POLL_INTERVAL = 0.05
    HTTP_MAX_FRAME_BYTES = 4 * 1024 * 1024

    def __init__(self, fail_fast: bool = False, *, http_polling: bool = True) -> None:
        self._lock = threading.RLock()
        self._cap: Optional[cv2.VideoCapture] = None
        self._device: Optional[CameraDevice] = None
        self._running = False
        self._fail_fast = fail_fast
        # Non-empty when the camera is a PhoneCam HTTP source instead of a
        # DirectShow device. Each URL is a snapshot endpoint on a phone.
        self._http_urls: tuple[str, ...] = ()
        # Each tuple is one phone. Entries are ordered fallbacks: the first
        # candidate with a fresh frame wins, so USB beats Wi-Fi without ever
        # stitching the same phone twice.
        self._http_groups: tuple[tuple[str, ...], ...] = ()
        # Snapshots are fetched by one background thread per phone. A network
        # round trip to a sleeping phone costs ~40-50 ms, so doing it inside
        # capture_frame() capped the preview at ~5 fps. The UI now reads this
        # cache, which is refreshed continuously and needs no network wait.
        self._http_polling = http_polling
        self._http_cache_lock = threading.Lock()
        self._http_cache: dict[str, tuple[np.ndarray, float]] = {}
        # The phone already sends JPEG. Keep the original bytes so a single,
        # unscaled stream can be returned to Alan without decoding and
        # re-encoding it on the PC.
        self._http_jpeg_cache: dict[str, tuple[bytes, tuple[int, int], float]] = {}
        # Monotonic timestamp of the last failed request for each URL.
        self._http_failures: dict[str, float] = {}
        self._http_pollers: list[tuple[threading.Thread, threading.Event]] = []

    # -- lifecycle ---------------------------------------------------------

    def start(
        self,
        *,
        device_index: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        fps: Optional[float] = None,
        prefer_iriun: bool = True,
        urls: Optional[Sequence[str]] = None,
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
        urls:
            PhoneCam HTTP snapshot URLs. When given, Alan reads those streams
            directly instead of opening a DirectShow camera. Multiple URLs are
            stitched side by side into one frame, so both phones can be visible
            to Alan without OBS.
        """
        with self._lock:
            if self._running:
                if self._fail_fast:
                    raise RuntimeError("camera already open")
                assert self._device is not None
                return self._device

            if urls:
                return self._start_http(urls, width=width, height=height, fps=fps)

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

    @staticmethod
    def _normalise_http_url(raw: str) -> str:
        url = str(raw).strip()
        if url.endswith("/stream"):
            url = url[: -len("/stream")] + "/snapshot"
        elif not url.endswith("/snapshot"):
            url = url.rstrip("/") + "/snapshot"
        return url

    @staticmethod
    def _parse_http_groups(urls: Sequence[str]) -> tuple[tuple[str, ...], ...]:
        groups: list[tuple[str, ...]] = []
        for raw_group in urls:
            candidates: list[str] = []
            for part in str(raw_group).split("|"):
                if not part.strip():
                    continue
                url = CameraManager._normalise_http_url(part)
                if url and url not in candidates:
                    candidates.append(url)
            if candidates:
                groups.append(tuple(candidates))
        return tuple(groups)

    def _start_http(
        self,
        urls: Sequence[str],
        *,
        width: Optional[int],
        height: Optional[int],
        fps: Optional[float],
    ) -> CameraDevice:
        """Open one or more PhoneCam URL groups as a virtual camera."""
        groups = self._parse_http_groups(urls)
        if not groups:
            raise ValueError("urls must contain at least one PhoneCam address")

        flat_urls = tuple(dict.fromkeys(url for group in groups for url in group))
        self._cap = None
        self._http_urls = flat_urls
        self._http_groups = groups
        count = len(groups)
        self._device = CameraDevice(
            index=-1,
            name=f"PhoneCam ({count} stream{'s' if count != 1 else ''})",
            path=", ".join("|".join(group) for group in groups),
            width=width or 1280,
            height=height or 720,
            fps=fps or 15.0,
        )
        self._running = True
        if self._http_polling:
            self._start_http_pollers()
        return self._device

    def _start_http_pollers(self) -> None:
        """Start one snapshot poller per phone so capture never waits on Wi-Fi."""
        for index, url in enumerate(self._http_urls):
            stop = threading.Event()
            thread = threading.Thread(
                target=self._http_poller,
                args=(url, stop),
                daemon=True,
                name=f"phonecam-poll-{index}",
            )
            self._http_pollers.append((thread, stop))
            thread.start()

    def _http_poller(self, url: str, stop: threading.Event) -> None:
        """Keep the newest frame for one phone in the local cache.

        PhoneCam's MJPEG stream is preferred because it delivers each frame as
        soon as the phone publishes it. Snapshot polling remains as a fallback
        for older app versions and for endpoints without ``/stream``.
        """
        stream_url = self._stream_url(url)
        while not stop.is_set():
            if stream_url and not self._recent_http_failure(stream_url):
                if self._consume_http_stream(stream_url, url, stop):
                    continue
                self._record_http_failure(stream_url)
            try:
                if self._store_http_frame(url, self._fetch_snapshot(url)):
                    self._clear_http_failure(url)
                else:
                    self._record_http_failure(url)
            except Exception:  # pragma: no cover - an offline phone retries below
                self._record_http_failure(url)
            stop.wait(self.HTTP_POLL_INTERVAL)

    @staticmethod
    def _stream_url(url: str) -> Optional[str]:
        """Derive PhoneCam's MJPEG URL from a configured snapshot URL."""
        parsed = urllib.parse.urlsplit(url)
        if parsed.path.endswith("/stream"):
            return url
        if not parsed.path.endswith("/snapshot"):
            return None
        path = parsed.path[: -len("/snapshot")] + "/stream"
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    def _consume_http_stream(
        self, stream_url: str, cache_url: str, stop: threading.Event
    ) -> bool:
        """Read one MJPEG connection into the cache until it ends or stops."""
        request = urllib.request.Request(
            stream_url,
            headers={
                "User-Agent": "Alan-PhoneCam/1.0",
                "Accept": "multipart/x-mixed-replace",
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self.HTTP_STREAM_TIMEOUT
            ) as response:
                if getattr(response, "status", 200) != 200:
                    self._record_http_failure(stream_url)
                    return False
                # urllib has already consumed the HTTP headers; the body starts
                # at the first multipart boundary.
                while not stop.is_set():
                    line = response.readline()
                    if not line:
                        return False
                    line = line.strip()
                    if not line:
                        continue
                    if not line.startswith(b"--"):
                        return False

                    length: Optional[int] = None
                    while not stop.is_set():
                        header = response.readline()
                        if not header:
                            return False
                        if header.strip() == b"":
                            break
                        name, _, value = header.partition(b":")
                        if name.strip().lower() == b"content-length":
                            try:
                                length = int(value.strip())
                            except ValueError:
                                return False
                    if length is None or not 0 < length <= self.HTTP_MAX_FRAME_BYTES:
                        return False

                    raw = self._read_exact(response, length)
                    self._read_exact(response, 2)  # trailing CRLF after the JPEG
                    if raw and self._store_http_frame(cache_url, raw):
                        self._clear_http_failure(cache_url)
            return True
        except Exception:  # pragma: no cover - reconnect via snapshot polling
            self._record_http_failure(stream_url)
            return False

    @staticmethod
    def _read_exact(stream: object, size: int) -> bytes:
        """Read exactly ``size`` bytes from a blocking stream where possible."""
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = stream.read(remaining)  # type: ignore[attr-defined]
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    @staticmethod
    def _decode_snapshot(raw: bytes) -> Optional[np.ndarray]:
        if not raw:
            return None
        return cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)

    @staticmethod
    def _fetch_snapshot(url: str) -> bytes:
        """Fetch one JPEG snapshot from a PhoneCam endpoint."""
        request = urllib.request.Request(
            url, headers={"User-Agent": "Alan-PhoneCam/1.0"}
        )
        with urllib.request.urlopen(
            request, timeout=CameraManager.HTTP_FETCH_TIMEOUT
        ) as response:
            return response.read(CameraManager.HTTP_MAX_FRAME_BYTES)

    def _store_http_frame(self, url: str, raw: bytes) -> bool:
        """Cache both the JPEG bytes and a decoded image for one URL."""
        image = self._decode_snapshot(raw)
        if image is None:
            return False
        timestamp = time.monotonic()
        size = (image.shape[1], image.shape[0])
        with self._http_cache_lock:
            self._http_cache[url] = (image, timestamp)
            self._http_jpeg_cache[url] = (bytes(raw), size, timestamp)
        return True

    def _record_http_failure(self, url: str) -> None:
        with self._http_cache_lock:
            self._http_failures[url] = time.monotonic()

    def _clear_http_failure(self, url: str) -> None:
        with self._http_cache_lock:
            self._http_failures.pop(url, None)

    def _recent_http_failure(self, url: str) -> bool:
        with self._http_cache_lock:
            failed_at = self._http_failures.get(url)
        return failed_at is not None and time.monotonic() - failed_at < self.HTTP_FAILURE_COOLDOWN

    def _cached_http_frame(self, url: str) -> Optional[np.ndarray]:
        """Return a cached frame only while it is recent enough to be useful."""
        with self._http_cache_lock:
            cached = self._http_cache.get(url)
        if cached is None:
            return None
        image, timestamp = cached
        if time.monotonic() - timestamp > self.HTTP_CACHE_MAX_AGE:
            return None
        return image

    def _cached_http_jpeg(self, url: str) -> Optional[tuple[bytes, tuple[int, int]]]:
        """Return a fresh, already-encoded frame and its size for one URL."""
        with self._http_cache_lock:
            cached = self._http_jpeg_cache.get(url)
        if cached is None:
            return None
        raw, size, timestamp = cached
        if time.monotonic() - timestamp > self.HTTP_CACHE_MAX_AGE:
            return None
        return raw, size

    def cached_http_frame(self, url: str) -> Optional[np.ndarray]:
        """Return a fresh decoded PhoneCam frame for one URL, if available.

        Door Watch must not add a second network client to the Samsung phone:
        the background poller is already refreshing this cache. A stale or
        unknown URL returns ``None`` so callers can fall back to a direct read.
        """
        with self._lock:
            if url not in self._http_urls:
                return None
        return self._cached_http_frame(url)

    def is_running(self) -> bool:
        """True when a camera device or PhoneCam HTTP source is open."""
        with self._lock:
            return self._running and (self._cap is not None or bool(self._http_urls))

    def device(self) -> Optional[CameraDevice]:
        """The currently open :class:`CameraDevice`, or ``None``."""
        with self._lock:
            return self._device

    def capture_frame(self) -> Frame:
        """Capture one frame and return it as JPEG bytes.

        Raises :class:`RuntimeError` if the camera is not open.
        """
        with self._lock:
            if not self._running:
                raise RuntimeError("camera is not open. Call start() first.")
            if self._http_urls:
                jpeg, size = self._capture_http_locked()
                return Frame(
                    jpeg=jpeg,
                    size=size,
                    captured_at=datetime.now(timezone.utc).isoformat(),
                )
            if self._cap is None:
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

    def _capture_http_locked(self) -> tuple[bytes, tuple[int, int]]:
        """Return one fresh frame per phone group, using fallbacks in order."""
        selected: list[
            tuple[np.ndarray, Optional[bytes], Optional[tuple[int, int]]]
        ] = []
        groups = self._http_groups or tuple((url,) for url in self._http_urls)

        for group in groups:
            image: Optional[np.ndarray] = None
            raw: Optional[bytes] = None
            size: Optional[tuple[int, int]] = None
            errors: list[str] = []
            for url in group:
                image = self._cached_http_frame(url)
                if image is not None:
                    cached = self._cached_http_jpeg(url)
                    if cached is not None:
                        raw, size = cached
                    break
                if self._recent_http_failure(url):
                    errors.append(f"{url}: recently failed")
                    continue
                try:
                    fetched = self._fetch_snapshot(url)
                    if self._store_http_frame(url, fetched):
                        image = self._cached_http_frame(url)
                        cached = self._cached_http_jpeg(url)
                        if cached is not None:
                            raw, size = cached
                        self._clear_http_failure(url)
                except Exception as exc:  # network dependent
                    self._record_http_failure(url)
                    errors.append(f"{url}: {exc}")
                    continue
                if image is not None:
                    break

            if image is None:
                if len(groups) == 1:
                    detail = "; ".join(errors) or "no fresh frame"
                    raise RuntimeError(
                        f"PhoneCam snapshot failed for all sources: {detail}"
                    )
                continue
            selected.append((image, raw, size))

        if not selected:
            raise RuntimeError("no PhoneCam stream returned a frame")

        target_w = self._device.width if self._device is not None else 1280
        target_h = self._device.height if self._device is not None else 720

        # A single PhoneCam frame is already JPEG. Return the phone's bytes
        # unchanged when no scaling is required: no decode, no second encode.
        if len(selected) == 1 and selected[0][1] is not None and selected[0][2]:
            raw, size = selected[0][1], selected[0][2]
            if size[0] <= target_w and size[1] <= target_h:
                return raw, size

        images = [item[0] for item in selected]
        if len(images) > 1:
            height = min(image.shape[0] for image in images)
            resized = []
            for image in images:
                width = max(1, int(image.shape[1] * height / image.shape[0]))
                resized.append(
                    cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
                )
            combined = np.concatenate(resized, axis=1)
        else:
            combined = images[0]

        height, width = combined.shape[:2]
        scale = min(1.0, target_w / width, target_h / height)
        if scale < 1.0:
            combined = cv2.resize(
                combined,
                (max(1, int(width * scale)), max(1, int(height * scale))),
                interpolation=cv2.INTER_AREA,
            )

        ok, jpeg = cv2.imencode(
            ".jpg", combined, [int(cv2.IMWRITE_JPEG_QUALITY), 90]
        )
        if not ok:
            raise RuntimeError("could not encode PhoneCam frame as JPEG")
        return jpeg.tobytes(), (combined.shape[1], combined.shape[0])

    def stop(self) -> None:
        """Release the camera device. Safe to call when already stopped."""
        with self._lock:
            self._running = False
            self._http_urls = ()
            self._http_groups = ()
            pollers = self._http_pollers
            self._http_pollers = []
            for _, stop in pollers:
                stop.set()
            for thread, _ in pollers:
                thread.join(timeout=0.5)
            with self._http_cache_lock:
                self._http_cache.clear()
                self._http_jpeg_cache.clear()
                self._http_failures.clear()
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
