"""Samsung-only door entry/exit greeting watcher.

One PhoneCam snapshot endpoint is polled locally. Cheap frame differencing in
a configurable door region creates temporary motion candidates; the VLM is
asked only after the same candidate crosses a virtual doorway line. The VLM
verifies *what* happened. Only a confident matching ``ENTER`` or ``EXIT``
produces a formal greeting, shown as text and spoken through Alan's TTS.

Motion evidence is kept for a short rolling window so a person who walks into
the doorway and then stops still produces a decision. A per-direction cooldown
prevents duplicate greetings without swallowing an immediate opposite crossing.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import cv2
import numpy as np

from ..camera.manager import Frame
from ..config import DoorWatchSettings
from .person_tracker import (
    CrossingCandidate,
    CrossingLine,
    Detection,
    MotionCandidateTracker,
    detect_motion_candidates,
)


#: Three frames (before / during / after) are stitched left-to-right. The prompt
#: is deliberately short and forced-choice so the local VLM cannot spend its
#: token budget on open-ended reasoning instead of a usable decision.
DOOR_WATCH_PROMPT = (
    "Inside room camera facing door. Three frames left to right: before, "
    "during, after door motion. Person entering = ENTER. Person leaving = "
    "EXIT. Door or curtain motion alone, no person, or unsure = NONE. "
    "Reply with one word only: ENTER, EXIT, or NONE."
)
#: The tracker supplies only a provisional direction. The VLM is the semantic
#: verifier and must agree; a disagreement is always silent.
DOOR_WATCH_CROSSING_SUFFIX = (
    " Motion tracker: the same temporary candidate moved {from_side} to "
    "{to_side} across the doorway line, provisional {direction} "
    "(confidence {confidence:.2f}). Confirm only if the frames show a person "
    "making that same crossing. Door/curtain motion alone, no person, "
    "opposite direction, or uncertainty = NONE."
)

_DECISION_RE = re.compile(r"^(ENTER|EXIT|NONE|UNCERTAIN)\b", re.IGNORECASE)
_ENTER_RE = re.compile(
    r"\b(enter|enters|entered|entering|come in|comes in|came in|coming in)\b",
    re.IGNORECASE,
)
_EXIT_RE = re.compile(
    r"\b(exit|exits|exited|exiting|leave|leaves|left|leaving|"
    r"go out|goes out|went out|going out)\b",
    re.IGNORECASE,
)
_NONE_RE = re.compile(
    r"\b(no one|nobody|no person|not crossing|nothing)\b", re.IGNORECASE
)
_UNCERTAIN_RE = re.compile(
    r"\b(uncertain|unsure|unclear|cannot tell|can't tell)\b", re.IGNORECASE
)
_MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
#: The Samsung phone sometimes takes >3 s to answer even when idle. A direct
#: read is now only a fallback (the shared CameraManager cache is preferred).
_SNAPSHOT_TIMEOUT_SECONDS = 8.0
#: Three frames scaled to 160 px high keep a crossing readable while staying
#: inside the fast door VLM's latency budget. Benchmarked on this machine: at
#: 240 px the 2B model took ~7.4 s median; at 160 px it took ~1.3-1.9 s warm.
_VLM_FRAME_HEIGHT = 160
#: Cold image inference measured 5-23 s here; warm-up runs before polling and
#: may take longer than the normal decision ceiling.
_WARMUP_TIMEOUT_SECONDS = 90.0
#: Idle residency probes must stay far below one poll interval so they never
#: delay a motion-triggered decision.
_RESIDENCY_TIMEOUT_SECONDS = 2.0
#: Keep status small in an always-on process: only recent verifications matter.
_MAX_VERIFICATIONS = 20


@dataclass
class DoorWatchConfig:
    """Runtime configuration for :class:`DoorWatch`."""

    enabled: bool = True
    snapshot_url: str = "http://192.168.1.30:8080/snapshot"
    #: Normalised (left, top, width, height) rectangle.
    roi: tuple[float, float, float, float] = (0.10, 0.05, 0.80, 0.85)
    poll_interval_seconds: float = 0.5
    motion_threshold: int = 32
    motion_ratio: float = 0.02
    debounce_seconds: float = 0.4
    cooldown_seconds: float = 8.0
    #: Same-direction greetings are suppressed for ``cooldown_seconds``. An
    #: opposite crossing may be considered after this shorter interval.
    direction_cooldown_seconds: float = 2.0
    #: Keep this many seconds of snapshots so brief motion remains usable after
    #: the person stops moving.
    buffer_seconds: float = 5.0
    #: Retry only when the VLM returns an empty/malformed reply. A non-empty
    #: UNCERTAIN or NONE is a decision, not a transport failure.
    vlm_retries: int = 1
    #: A decision computed from frames older than this is discarded instead of
    #: becoming a late greeting after someone has already left the doorway.
    max_decision_age_seconds: float = 5.0
    #: Fast local VLM dedicated to forced-choice door decisions.
    prefer_provider: str = "ollama-door-vision"
    warmup_url: str = "http://127.0.0.1:11434/api/generate"
    warmup_model: str = "qwen3.5:2b-q4_K_M"
    #: Recheck resident models this often and reload the door model if an
    #: on-demand 4B request evicted it. 0 disables the recheck.
    warmup_recheck_seconds: float = 30.0
    entry_message: str = "Hello. Welcome back. It is good to see you."
    exit_message: str = "Goodbye. Take care, and see you soon."
    prompt: str = DOOR_WATCH_PROMPT

    # Motion-candidate crossing tracker. See DoorWatchSettings for the meaning
    # of each calibration value. No field here claims person recognition.
    crossing_line_orientation: str = "vertical"
    crossing_line_position: float = 0.78
    crossing_line_start: float = 0.35
    crossing_line_end: float = 0.72
    crossing_line_tolerance: float = 0.06
    crossing_inside_side: str = "left"
    candidate_max_distance: float = 0.45
    candidate_max_misses: int = 6
    candidate_history: int = 12
    candidate_min_side_samples: int = 2
    candidate_min_travel: float = 0.06
    candidate_rearm_seconds: float = 3.0
    candidate_min_area: float = 0.004
    candidate_max_area: float = 0.35
    candidate_max_count: int = 4

    @classmethod
    def from_settings(cls, settings: DoorWatchSettings) -> "DoorWatchConfig":
        return cls(
            enabled=settings.enabled,
            snapshot_url=settings.snapshot_url,
            roi=tuple(float(value) for value in settings.roi),
            poll_interval_seconds=settings.poll_interval_seconds,
            motion_threshold=settings.motion_threshold,
            motion_ratio=settings.motion_ratio,
            debounce_seconds=settings.debounce_seconds,
            cooldown_seconds=settings.cooldown_seconds,
            direction_cooldown_seconds=settings.direction_cooldown_seconds,
            buffer_seconds=settings.buffer_seconds,
            vlm_retries=settings.vlm_retries,
            max_decision_age_seconds=settings.max_decision_age_seconds,
            prefer_provider=settings.prefer_provider,
            warmup_url=settings.warmup_url,
            warmup_model=settings.warmup_model,
            warmup_recheck_seconds=settings.warmup_recheck_seconds,
            entry_message=settings.entry_message,
            exit_message=settings.exit_message,
            prompt=settings.prompt or DOOR_WATCH_PROMPT,
            crossing_line_orientation=settings.crossing_line_orientation,
            crossing_line_position=settings.crossing_line_position,
            crossing_line_start=settings.crossing_line_start,
            crossing_line_end=settings.crossing_line_end,
            crossing_line_tolerance=settings.crossing_line_tolerance,
            crossing_inside_side=settings.crossing_inside_side,
            candidate_max_distance=settings.candidate_max_distance,
            candidate_max_misses=settings.candidate_max_misses,
            candidate_history=settings.candidate_history,
            candidate_min_side_samples=settings.candidate_min_side_samples,
            candidate_min_travel=settings.candidate_min_travel,
            candidate_rearm_seconds=settings.candidate_rearm_seconds,
            candidate_min_area=settings.candidate_min_area,
            candidate_max_area=settings.candidate_max_area,
            candidate_max_count=settings.candidate_max_count,
        )


def clamp_roi(roi: Any) -> tuple[float, float, float, float]:
    """Return a normalised, inside-the-frame ROI."""
    try:
        values = [float(value) for value in roi]
    except (TypeError, ValueError):
        values = [0.0, 0.0, 1.0, 1.0]
    if len(values) != 4:
        values = [0.0, 0.0, 1.0, 1.0]
    left = max(0.0, min(1.0, values[0]))
    top = max(0.0, min(1.0, values[1]))
    width = max(0.01, min(1.0 - left, values[2]))
    height = max(0.01, min(1.0 - top, values[3]))
    return (left, top, width, height)


def parse_decision(text: object) -> str:
    """Parse one forced choice from untrusted VLM output.

    The prompt asks for a single token, but the local model sometimes answers in
    a short sentence. Accept bounded sentence forms; never treat an unrelated
    description as a greeting trigger.
    """
    cleaned = str(text or "").strip().upper().strip("`\"' .,:;!|*")
    match = _DECISION_RE.match(cleaned)
    if match:
        return match.group(1)
    if _UNCERTAIN_RE.search(cleaned):
        return "UNCERTAIN"
    if _NONE_RE.search(cleaned):
        return "NONE"
    if _ENTER_RE.search(cleaned):
        return "ENTER"
    if _EXIT_RE.search(cleaned):
        return "EXIT"
    return ""


def motion_ratio(
    previous: np.ndarray,
    current: np.ndarray,
    roi: tuple[float, float, float, float],
    threshold: int,
) -> float:
    """Fraction of noticeably changed pixels inside the ROI."""
    if previous.shape != current.shape or previous.ndim < 2 or current.ndim < 2:
        return 0.0
    grey_before = cv2.cvtColor(previous, cv2.COLOR_BGR2GRAY)
    grey_after = cv2.cvtColor(current, cv2.COLOR_BGR2GRAY)
    height, width = grey_before.shape[:2]
    left, top, roi_w, roi_h = clamp_roi(roi)
    x1 = min(width - 1, int(left * width))
    y1 = min(height - 1, int(top * height))
    x2 = max(x1 + 1, min(width, int((left + roi_w) * width)))
    y2 = max(y1 + 1, min(height, int((top + roi_h) * height)))
    changed = cv2.absdiff(grey_before[y1:y2, x1:x2], grey_after[y1:y2, x1:x2])
    mask = (changed > max(1, int(threshold))).astype(np.uint8)
    return float(cv2.countNonZero(mask)) / max(1, mask.size)


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fetch_snapshot(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Alan-DoorWatch/1.0"})
    with urllib.request.urlopen(request, timeout=_SNAPSHOT_TIMEOUT_SECONDS) as response:
        return response.read(_MAX_SNAPSHOT_BYTES)


def _warmup_chat_url(url: str) -> str:
    """Point the image warm-up at the same Ollama server as the text warm-up."""
    base = url.rstrip("/")
    if base.endswith("/api/generate"):
        return base[: -len("/api/generate")] + "/api/chat"
    return base + "/chat"


def _warmup_ps_url(url: str) -> str:
    """Point the residency check at the same Ollama server as warm-up."""
    base = url.rstrip("/")
    if base.endswith("/api/generate"):
        return base[: -len("/api/generate")] + "/api/ps"
    if base.endswith("/api/chat"):
        return base[: -len("/api/chat")] + "/api/ps"
    return base.rstrip("/") + "/api/ps"


def _warmup_image_b64() -> str:
    """A small but representative composite for Ollama's image path."""
    image = np.full((_VLM_FRAME_HEIGHT, _VLM_FRAME_HEIGHT * 4, 3), 128, dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        raise ValueError("could not encode door-watch warm-up image")
    return base64.b64encode(encoded.tobytes()).decode("ascii")


def _decode_snapshot(raw: bytes) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("PhoneCam snapshot was not a valid image")
    return image


def _encode_frame(image: np.ndarray) -> Frame:
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        raise ValueError("could not encode door-watch frame")
    return Frame(jpeg=encoded.tobytes(), size=(image.shape[1], image.shape[0]), captured_at=_timestamp())


def stitch_frames(frames: list[Frame]) -> Frame:
    """Stitch before/during/after frames side by side for the VLM."""
    images = [_decode_snapshot(frame.jpeg) for frame in frames]
    height = min(_VLM_FRAME_HEIGHT, min(image.shape[0] for image in images))
    resized = []
    for image in images:
        width = max(1, int(image.shape[1] * height / image.shape[0]))
        resized.append(cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA))
    return _encode_frame(np.concatenate(resized, axis=1))


class DoorWatch:
    """Poll one phone camera and greet confirmed door crossings.

    The public :meth:`process_once` performs exactly one observation cycle and
    is synchronous so tests can drive it deterministically. :meth:`start` runs
    that same method on a daemon thread at ``poll_interval_seconds``.
    """

    def __init__(
        self,
        engine: Any,
        *,
        config: Optional[DoorWatchConfig] = None,
        fetcher: Optional[Callable[[str], bytes]] = None,
        snapshot_source: Optional[Callable[[str], Optional[np.ndarray]]] = None,
        clock: Optional[Callable[[], float]] = None,
        speaker: Optional[Callable[[str], Any]] = None,
        sleep: Optional[Callable[[float], Any]] = None,
    ) -> None:
        self._engine = engine
        self.config = config or DoorWatchConfig()
        self._fetcher = fetcher or _fetch_snapshot
        # Prefer the shared CameraManager cache when the runtime supplies it.
        # The Samsung endpoint is single-client and sometimes stalls; opening a
        # second poller here made both the preview and Door Watch lose frames.
        self._snapshot_source = snapshot_source
        self._clock = clock or time.monotonic
        self._speaker = speaker
        self._sleep = sleep or time.sleep
        self._lock = threading.RLock()
        # Cycles are serialized separately from state. The HTTP health endpoint
        # must not wait behind a slow snapshot fetch or Ollama inference.
        self._processing_lock = threading.Lock()
        self._roi_version = 0
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._frames: deque[tuple[float, np.ndarray]] = deque()
        self._motion_since: Optional[float] = None
        self._motion_before: Optional[np.ndarray] = None
        self._motion_during: Optional[np.ndarray] = None
        self._motion_ratio_peak = 0.0
        self._pending_since: Optional[float] = None
        self._pending_before: Optional[np.ndarray] = None
        self._pending_during: Optional[np.ndarray] = None
        self._pending_after: Optional[np.ndarray] = None
        self._pending_ratio = 0.0
        self._pending_crossing: Optional[CrossingCandidate] = None
        self._last_greeting_at = 0.0
        self._last_greeting_kind = ""
        self._cooldown_acknowledged = False
        self._last_greeting_by_direction: dict[str, float] = {}
        self._last_decision = ""
        self._last_event: Optional[dict[str, Any]] = None
        self._last_timings: dict[str, float] = {
            "snapshot_ms": 0.0,
            "motion_ms": 0.0,
            "stitch_ms": 0.0,
            "vlm_ms": 0.0,
            "greeting_ms": 0.0,
            "cycle_ms": 0.0,
        }
        self._last_error: Optional[str] = None
        self._last_motion_ratio = 0.0
        self._last_snapshot_ok: Optional[str] = None
        self._last_vlm_ok: Optional[str] = None
        self._tracker = self._build_tracker()
        self._last_candidate_count = 0
        self._last_crossing: Optional[dict[str, Any]] = None
        self._vlm_verifications: deque[dict[str, Any]] = deque(
            maxlen=_MAX_VERIFICATIONS
        )
        self._consecutive_failures = 0
        self._warmup_ok = False
        self._next_residency_check = 0.0
        self._event_id = 0

    # -- control -----------------------------------------------------------

    def set_speaker(self, speaker: Optional[Callable[[str], Any]]) -> None:
        with self._lock:
            self._speaker = speaker

    def set_roi(self, roi: Any) -> tuple[float, float, float, float]:
        with self._lock:
            self.config.roi = clamp_roi(roi)
            self._roi_version += 1
            self._reset_pending()
            self._reset_motion()
            self._reset_tracking()
            self._frames.clear()
            return self.config.roi

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return True
            if not self.config.enabled:
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="door-watch"
            )
            self._running = True
            self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._running = False
            self._thread = None

    def close(self) -> None:
        """Runtime cleanup hook: stop the background thread."""
        self.stop()

    def _build_tracker(self) -> MotionCandidateTracker:
        line = CrossingLine(
            orientation=self.config.crossing_line_orientation,
            position=self.config.crossing_line_position,
            start=self.config.crossing_line_start,
            end=self.config.crossing_line_end,
            tolerance=self.config.crossing_line_tolerance,
            inside_side=self.config.crossing_inside_side,
        )
        return MotionCandidateTracker(
            line,
            max_distance=self.config.candidate_max_distance,
            max_misses=self.config.candidate_max_misses,
            history=self.config.candidate_history,
            min_side_samples=self.config.candidate_min_side_samples,
            min_travel=self.config.candidate_min_travel,
            rearm_seconds=self.config.candidate_rearm_seconds,
        )

    def _reset_tracking(self) -> None:
        """Drop temporary tracks after a geometry or camera disruption."""
        self._tracker.reset()
        self._last_candidate_count = 0
        self._last_crossing = None

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def _loop(self) -> None:
        # Warm the local model before the first crossing so detection does not
        # pay the model-load delay at the moment someone walks in.
        try:
            self.warmup()
        except Exception:  # pragma: no cover - best-effort background warm-up
            pass
        while not self._stop.is_set():
            try:
                self._refresh_residency_if_needed()
                self.process_once()
            except Exception as exc:  # pragma: no cover - loop must survive
                with self._lock:
                    self._record_failure(exc)
            self._stop.wait(max(0.1, self.config.poll_interval_seconds))

    # -- observation -------------------------------------------------------

    def _reset_pending(self) -> None:
        self._pending_since = None
        self._pending_before = None
        self._pending_during = None
        self._pending_after = None
        self._pending_ratio = 0.0
        self._pending_crossing = None

    def _reset_motion(self) -> None:
        self._motion_since = None
        self._motion_before = None
        self._motion_during = None
        self._motion_ratio_peak = 0.0

    def _record_failure(self, exc: BaseException) -> None:
        self._last_error = f"{type(exc).__name__}: {exc}"
        self._consecutive_failures += 1
        self._reset_pending()
        self._reset_motion()
        self._reset_tracking()

    def _prune_frames(self, now: float) -> None:
        cutoff = now - max(0.5, self.config.buffer_seconds)
        while self._frames and self._frames[0][0] < cutoff:
            self._frames.popleft()

    def _detect_crossings(
        self,
        previous: Optional[np.ndarray],
        current: np.ndarray,
        now: float,
    ) -> list[CrossingCandidate]:
        """Update temporary motion tracks and return verified side transitions.

        The detections here are frame-difference regions, not people. A returned
        crossing is only a *candidate* for the VLM verifier.
        """
        detections: list[Detection] = []
        if previous is not None:
            detections = detect_motion_candidates(
                previous,
                current,
                self.config.roi,
                self.config.motion_threshold,
                self.config.candidate_min_area,
                self.config.candidate_max_area,
                self.config.candidate_max_count,
            )
        crossings = self._tracker.update(detections, now)
        self._last_candidate_count = len(detections)
        for crossing in crossings:
            record = {
                "track_id": crossing.track_id,
                "direction": crossing.direction,
                "confidence": crossing.confidence,
                "from_side": crossing.from_side,
                "to_side": crossing.to_side,
                "centroid": [round(value, 4) for value in crossing.centroid],
                "bbox": [round(value, 4) for value in crossing.bbox],
                "at": round(crossing.at, 3),
                "elapsed": round(crossing.elapsed, 3),
            }
            self._last_crossing = record
        return crossings

    def _record_verification(self, record: dict[str, Any]) -> None:
        """Append a verification record without letting status grow forever."""
        self._vlm_verifications.append(record)
        if len(self._vlm_verifications) > _MAX_VERIFICATIONS:
            del self._vlm_verifications[:-_MAX_VERIFICATIONS]

    def _crossing_prompt(self, crossing: CrossingCandidate) -> str:
        return self.config.prompt

    @staticmethod
    def _post_warmup(url: str, payload: dict[str, Any], timeout: float) -> None:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
        if status >= 400:
            raise ValueError(f"warmup returned HTTP {status}")

    def warmup(self) -> bool:
        """Load both the model and Ollama's image path before the first crossing.

        A text-only warm-up was not enough: the first image request still paid
        5-23 s of one-time vision setup and was rejected by the old 5 s decision
        ceiling. The second identical request took ~0.25 s. Warm-up therefore
        sends one representative composite before polling starts.
        """
        model = self.config.warmup_model
        try:
            self._post_warmup(
                self.config.warmup_url,
                {
                    "model": model,
                    "prompt": "hi",
                    "stream": False,
                    "think": False,
                    "keep_alive": "24h",
                    "options": {"num_predict": 1},
                },
                30.0,
            )
            self._post_warmup(
                _warmup_chat_url(self.config.warmup_url),
                {
                    "model": model,
                    "messages": [
                        {
                            "role": "user",
                            "content": "Reply with one word only: NONE.",
                            "images": [_warmup_image_b64()],
                        }
                    ],
                    "stream": False,
                    "think": False,
                    "keep_alive": "24h",
                    "options": {
                        "temperature": 0.0,
                        "num_predict": 1,
                        "num_ctx": 2048,
                    },
                },
                _WARMUP_TIMEOUT_SECONDS,
            )
        except Exception:
            with self._lock:
                # Warm-up failure is informational: the watcher keeps polling.
                self._warmup_ok = False
            return False
        with self._lock:
            self._warmup_ok = True
        return True

    def _resident_models(self) -> Optional[set[str]]:
        """Read Ollama's resident-model names from /api/ps, or None on bad data."""
        request = urllib.request.Request(
            _warmup_ps_url(self.config.warmup_url),
            headers={"User-Agent": "Alan-DoorWatch/1.0"},
        )
        with urllib.request.urlopen(request, timeout=_RESIDENCY_TIMEOUT_SECONDS) as response:
            status = int(getattr(response, "status", 200) or 200)
            if status >= 400:
                raise ValueError(f"residency check returned HTTP {status}")
            payload = json.loads(response.read(_MAX_SNAPSHOT_BYTES).decode("utf-8"))
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return None
        names: set[str] = set()
        for item in models:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and name:
                names.add(name)
        return names

    def _refresh_residency_if_needed(self) -> bool:
        """Reload the door VLM if an on-demand 4B call evicted it.

        Checks are rate-limited and skipped while a crossing is pending. A
        foreign resident model is left alone so a chat turn is never evicted
        mid-request; with keep_alive=0 it unloads immediately afterwards and the
        next idle check restores the door model.
        """
        interval = self.config.warmup_recheck_seconds
        if interval <= 0:
            return False
        now = self._clock()
        with self._lock:
            if (
                not self._warmup_ok
                or self._pending_since is not None
                or now < self._next_residency_check
            ):
                return False
            self._next_residency_check = now + interval
        try:
            resident = self._resident_models()
        except Exception as exc:  # pragma: no cover - network best effort
            with self._lock:
                self._last_error = (
                    f"residency check failed: {type(exc).__name__}: {exc}"
                )
            return False
        if resident is None:
            return False
        model = self.config.warmup_model
        if model in resident or any(name != model for name in resident):
            return False
        return self.warmup()

    def _current_frame(self, url: str) -> np.ndarray:
        """Read the newest Samsung frame with the fewest network calls."""
        if self._snapshot_source is not None:
            try:
                cached = self._snapshot_source(url)
            except Exception:
                cached = None
            if cached is not None:
                return cached
        return _decode_snapshot(self._fetcher(url))

    def process_once(self) -> bool:
        """Run one motion/VLM cycle. Return True only for a spoken greeting."""
        # Keep cycles serialized without holding the state lock during snapshot
        # fetches or VLM inference. The Neon health endpoint must stay responsive
        # even when Ollama takes many seconds to answer; otherwise the always-on
        # watchdog sees a timeout and restarts Alan in the middle of a greeting.
        with self._processing_lock:
            cycle_started = time.perf_counter()
            timings: dict[str, float] = {
                "snapshot_ms": 0.0,
                "motion_ms": 0.0,
                "stitch_ms": 0.0,
                "vlm_ms": 0.0,
                "greeting_ms": 0.0,
                "cycle_ms": 0.0,
            }
            try:
                with self._lock:
                    now = self._clock()
                    snapshot_url = self.config.snapshot_url
                    roi = self.config.roi
                    motion_threshold = self.config.motion_threshold
                    motion_ratio_threshold = self.config.motion_ratio
                    debounce_seconds = self.config.debounce_seconds
                    cooldown_seconds = self.config.cooldown_seconds
                    direction_cooldown_seconds = (
                        self.config.direction_cooldown_seconds
                    )
                    vlm_retries = self.config.vlm_retries
                    max_decision_age_seconds = self.config.max_decision_age_seconds
                    prompt = self.config.prompt
                    roi_version = self._roi_version

                snapshot_started = time.perf_counter()
                current = self._current_frame(snapshot_url)
                timings["snapshot_ms"] = (
                    time.perf_counter() - snapshot_started
                ) * 1000.0
                with self._lock:
                    self._last_snapshot_ok = _timestamp()
                    self._consecutive_failures = 0
                    previous_time = self._frames[-1][0] if self._frames else now
                    previous = self._frames[-1][1] if self._frames else None
                    self._frames.append((now, current))
                    self._prune_frames(now)

                motion_started = time.perf_counter()
                ratio = (
                    motion_ratio(previous, current, roi, motion_threshold)
                    if previous is not None
                    else 0.0
                )
                timings["motion_ms"] = (
                    time.perf_counter() - motion_started
                ) * 1000.0

                with self._lock:
                    self._last_motion_ratio = ratio
                    if ratio >= motion_ratio_threshold:
                        if self._motion_since is None:
                            # Remember the last stable frame before motion began.
                            self._motion_since = previous_time
                            self._motion_before = previous
                            self._motion_during = current
                            self._motion_ratio_peak = ratio
                        elif ratio > self._motion_ratio_peak:
                            self._motion_during = current
                            self._motion_ratio_peak = ratio
                        crossings = self._detect_crossings(previous, current, now)
                    else:
                        # Advance temporary tracks with an empty observation so
                        # occlusion/misses expire, but never spend time scanning
                        # a frame whose ROI did not change.
                        self._tracker.update([], now)
                        self._last_candidate_count = 0
                        crossings = []

                    if crossings:
                        crossing = max(crossings, key=lambda item: item.confidence)
                        if self._pending_since is None:
                            self._pending_since = self._motion_since or now
                            self._pending_before = (
                                self._motion_before
                                if self._motion_before is not None
                                else previous
                            )
                            self._pending_during = current
                            self._pending_crossing = crossing
                            self._pending_ratio = ratio
                        elif self._pending_crossing is None or (
                            crossing.confidence >= self._pending_crossing.confidence
                        ):
                            self._pending_during = current
                            self._pending_crossing = crossing

                    if self._pending_since is None or self._pending_crossing is None:
                        return False
                    if now - self._pending_since < debounce_seconds:
                        return False
                    # Do not re-ask the VLM immediately after a greeting: a
                    # single crossing can keep producing motion for a second.
                    if (
                        not self._cooldown_acknowledged
                        and self._last_greeting_at > 0.0
                        and now - self._last_greeting_at
                        <= direction_cooldown_seconds
                    ):
                        self._reset_pending()
                        self._reset_motion()
                        self._cooldown_acknowledged = True
                        return False

                    if self._roi_version != roi_version:
                        # The ROI changed while we were fetching; discard the
                        # stale observation instead of greeting from it.
                        self._reset_pending()
                        self._reset_motion()
                        return False

                    crossing = self._pending_crossing
                    kind = crossing.direction.lower()
                    last_same_direction = self._last_greeting_by_direction.get(
                        kind, float("-inf")
                    )
                    if now - last_same_direction < cooldown_seconds:
                        self._reset_pending()
                        self._reset_motion()
                        return False
                    if (
                        self._last_greeting_kind
                        and self._last_greeting_kind != kind
                        and now - self._last_greeting_at
                        < direction_cooldown_seconds
                    ):
                        self._reset_pending()
                        self._reset_motion()
                        return False

                    before = (
                        self._pending_before
                        if self._pending_before is not None
                        else (self._frames[0][1] if self._frames else current)
                    )
                    during = (
                        self._pending_during
                        if self._pending_during is not None
                        else current
                    )

                # Only a crossing candidate reaches this point. Fetch the final
                # frame now instead of on every trivial motion cycle.
                after_started = time.perf_counter()
                pending_after = self._current_frame(snapshot_url)
                timings["snapshot_ms"] += (
                    time.perf_counter() - after_started
                ) * 1000.0
                with self._lock:
                    self._pending_after = pending_after

                stitch_started = time.perf_counter()
                composite = stitch_frames(
                    [
                        _encode_frame(before),
                        _encode_frame(during),
                        _encode_frame(pending_after),
                    ]
                )
                timings["stitch_ms"] = (
                    time.perf_counter() - stitch_started
                ) * 1000.0

                decision_prompt = self._crossing_prompt(crossing)
                observation: Any = None
                description = ""
                decision = ""
                vlm_started = time.perf_counter()
                for attempt in range(max(1, vlm_retries + 1)):
                    observation = self._engine.analyze_frame(
                        composite,
                        decision_prompt,
                        mode="door_watch",
                        prefer_provider=self.config.prefer_provider,
                    )
                    description = str(getattr(observation, "description", "") or "")
                    with self._lock:
                        self._last_vlm_ok = _timestamp()
                    decision = parse_decision(description)
                    if decision or description.strip():
                        break
                timings["vlm_ms"] = (time.perf_counter() - vlm_started) * 1000.0

                # A slow answer describes the doorway as it was many seconds
                # ago. Never let it become a late greeting.
                decision_age = time.perf_counter() - cycle_started
                if decision_age > max_decision_age_seconds:
                    with self._lock:
                        self._last_decision = decision or "NONE"
                        self._last_error = (
                            "Decision discarded: "
                            f"{decision_age:.1f}s exceeded freshness limit"
                        )
                        self._record_verification(
                            {
                                "candidate_direction": crossing.direction,
                                "vlm_decision": decision or "NONE",
                                "agreement": False,
                                "confidence": crossing.confidence,
                                "track_id": crossing.track_id,
                            }
                        )
                        self._reset_pending()
                        self._reset_motion()
                    return False

                agreed = decision == crossing.direction
                with self._lock:
                    if self._roi_version != roi_version:
                        self._reset_pending()
                        self._reset_motion()
                        return False
                    self._last_decision = decision or "NONE"
                    self._record_verification(
                        {
                            "candidate_direction": crossing.direction,
                            "vlm_decision": decision or "NONE",
                            "agreement": agreed,
                            "confidence": crossing.confidence,
                            "track_id": crossing.track_id,
                        }
                    )
                    self._reset_pending()
                    self._reset_motion()

                # The tracker proposes; the VLM disposes. Any disagreement,
                # NONE, UNCERTAIN, or malformed answer stays silent.
                if not agreed:
                    return False
                greeting = (kind, self._message_for(decision))

                if greeting is None:
                    return False
                greeting_started = time.perf_counter()
                spoken = self._greet(greeting[0], greeting[1], observation)
                timings["greeting_ms"] = (
                    time.perf_counter() - greeting_started
                ) * 1000.0
                return spoken
            except Exception as exc:
                with self._lock:
                    self._record_failure(exc)
                return False
            finally:
                timings["cycle_ms"] = (
                    time.perf_counter() - cycle_started
                ) * 1000.0
                with self._lock:
                    self._last_timings = {
                        name: round(max(0.0, value), 3)
                        for name, value in timings.items()
                    }

    def _message_for(self, decision: str) -> str:
        return (
            self.config.entry_message
            if decision == "ENTER"
            else self.config.exit_message
        )

    def _greet(self, kind: str, message: str, observation: Any) -> bool:
        with self._lock:
            self._event_id += 1
            greeted_at = self._clock()
            self._last_greeting_at = greeted_at
            self._last_greeting_kind = kind
            self._cooldown_acknowledged = False
            self._last_greeting_by_direction[kind] = greeted_at
            self._last_event = {
                "id": self._event_id,
                "kind": kind,
                "message": message,
                "decision": self._last_decision,
                "description": str(getattr(observation, "description", ""))[:200],
                "model": str(getattr(observation, "model", ""))[:120],
                "captured_at": str(getattr(observation, "captured_at", ""))[:64],
                "speech_ok": False,
            }
            speaker = self._speaker

        # Speaking must not hold the state lock: Neon polls status continuously.
        speech_ok = False
        if speaker is None:
            with self._lock:
                self._last_error = "TTS unavailable: no speaker attached"
        else:
            try:
                speech_ok = bool(speaker(message))
                if not speech_ok:
                    with self._lock:
                        self._last_error = "TTS refused the greeting"
            except Exception as exc:
                with self._lock:
                    self._last_error = f"TTS failed: {type(exc).__name__}: {exc}"

        with self._lock:
            if speech_ok and self._last_error:
                # Any earlier failure is obsolete once a greeting was actually
                # spoken; status must describe the latest outcome, not history.
                self._last_error = None
            if self._last_event is not None and self._last_event.get("id") == self._event_id:
                self._last_event["speech_ok"] = speech_ok
        return speech_ok

    # -- status ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._lock:
            remaining = max(
                0.0, self.config.cooldown_seconds - (self._clock() - self._last_greeting_at)
            )
            return {
                "ok": True,
                "enabled": self.config.enabled,
                "running": self._running,
                "snapshot_url": self.config.snapshot_url,
                "roi": self.config.roi,
                "poll_interval_seconds": self.config.poll_interval_seconds,
                "motion_ratio": self.config.motion_ratio,
                "last_motion_ratio": round(self._last_motion_ratio, 4),
                "pending": self._pending_since is not None,
                "cooldown_remaining": round(remaining, 1),
                "direction_cooldown_seconds": self.config.direction_cooldown_seconds,
                "buffer_seconds": self.config.buffer_seconds,
                "buffer_frames": len(self._frames),
                "crossing_line": CrossingLine(
                    orientation=self.config.crossing_line_orientation,
                    position=self.config.crossing_line_position,
                    start=self.config.crossing_line_start,
                    end=self.config.crossing_line_end,
                    tolerance=self.config.crossing_line_tolerance,
                    inside_side=self.config.crossing_inside_side,
                ).as_dict(),
                "tracked_candidates": self._tracker.status(),
                "last_candidate_count": self._last_candidate_count,
                "last_crossing": dict(self._last_crossing) if self._last_crossing else None,
                "vlm_verifications": [
                    dict(item) for item in self._vlm_verifications
                ],
                "last_snapshot_ok": self._last_snapshot_ok,
                "last_vlm_ok": self._last_vlm_ok,
                "consecutive_failures": self._consecutive_failures,
                "warmup_ok": self._warmup_ok,
                "prefer_provider": self.config.prefer_provider,
                "warmup_model": self.config.warmup_model,
                "warmup_recheck_seconds": self.config.warmup_recheck_seconds,
                "last_decision": self._last_decision or None,
                "last_event": dict(self._last_event) if self._last_event else None,
                "last_timings": dict(self._last_timings),
                "last_error": self._last_error,
            }
