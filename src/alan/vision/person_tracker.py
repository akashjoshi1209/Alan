"""Motion-candidate tracking and virtual doorway-line crossing detection.

This module deliberately does **not** implement person recognition. It finds
small motion regions with frame differencing, gives them temporary track IDs,
and reports when one track moves across a configurable virtual line. Any
semantic claim that a person crossed is left to the separate door VLM verifier.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import cv2
import numpy as np


@dataclass(frozen=True)
class CrossingLine:
    """A normalised virtual threshold line."""

    # Calibrated from saved Samsung snapshots: inside centroids reach x~0.725
    # only at y~0.80, outside centroids start at x~0.68, and a vertical band at
    # x=0.70 +/- 0.04 separated the observed EXIT and ENTER trajectories.
    orientation: str = "vertical"
    position: float = 0.70
    start: float = 0.20
    end: float = 0.90
    tolerance: float = 0.04
    inside_side: str = "left"

    def __post_init__(self) -> None:
        orientation = str(self.orientation).strip().lower()
        if orientation not in ("vertical", "horizontal"):
            orientation = "vertical"
        inside = str(self.inside_side).strip().lower()
        valid = ("left", "right") if orientation == "vertical" else ("top", "bottom")
        if inside not in valid:
            inside = valid[0]
        start = max(0.0, min(0.99, float(self.start)))
        end = max(start + 0.01, min(1.0, float(self.end)))
        object.__setattr__(self, "orientation", orientation)
        object.__setattr__(self, "inside_side", inside)
        object.__setattr__(
            self, "position", max(0.01, min(0.99, float(self.position)))
        )
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "tolerance", max(0.0, min(0.45, float(self.tolerance))))

    def as_dict(self) -> dict[str, Any]:
        return {
            "orientation": self.orientation,
            "position": round(self.position, 4),
            "start": round(self.start, 4),
            "end": round(self.end, 4),
            "tolerance": round(self.tolerance, 4),
            "inside_side": self.inside_side,
        }

    def _axis(self, point: tuple[float, float]) -> tuple[float, float]:
        x, y = float(point[0]), float(point[1])
        return (x, y) if self.orientation == "vertical" else (y, x)

    def side(self, point: tuple[float, float]) -> Optional[str]:
        """Return ``inside``/``outside``, or None in the tolerance/end zone."""
        across, along = self._axis(point)
        if not (self.start <= along <= self.end):
            return None
        if abs(across - self.position) <= self.tolerance:
            return None
        positive = "right" if self.orientation == "vertical" else "bottom"
        point_side = positive if across > self.position else (
            "left" if self.orientation == "vertical" else "top"
        )
        return "inside" if point_side == self.inside_side else "outside"

    def alignment(self, point: tuple[float, float]) -> float:
        _, along = self._axis(point)
        midpoint = (self.start + self.end) / 2.0
        half = max(1e-6, (self.end - self.start) / 2.0)
        return max(0.0, 1.0 - abs(along - midpoint) / half)


@dataclass(frozen=True)
class Detection:
    """A motion candidate in normalised frame coordinates."""

    bbox: tuple[float, float, float, float]
    centroid: tuple[float, float]
    score: float = 1.0


@dataclass(frozen=True)
class CrossingCandidate:
    """A same-track side transition suitable for VLM verification."""

    track_id: int
    direction: str
    confidence: float
    from_side: str
    to_side: str
    centroid: tuple[float, float]
    bbox: tuple[float, float, float, float]
    at: float
    elapsed: float


@dataclass
class _Track:
    track_id: int
    centroid: tuple[float, float]
    bbox: tuple[float, float, float, float]
    side: Optional[str]
    side_samples: dict[str, int] = field(default_factory=dict)
    side_started_at: float = 0.0
    pending_from: Optional[str] = None
    pending_origin: Optional[tuple[float, tuple[float, float]]] = None
    pending_prior_samples: int = 0
    last_seen: float = 0.0
    misses: int = 0
    last_emission: float = float("-inf")
    history: deque[tuple[float, tuple[float, float], Optional[str]]] = field(
        default_factory=deque
    )


def _roi_bounds(
    roi: tuple[float, float, float, float], width: int, height: int
) -> tuple[int, int, int, int]:
    left, top, roi_w, roi_h = roi
    x1 = max(0, min(width - 1, int(float(left) * width)))
    y1 = max(0, min(height - 1, int(float(top) * height)))
    x2 = max(x1 + 1, min(width, int((float(left) + float(roi_w)) * width)))
    y2 = max(y1 + 1, min(height, int((float(top) + float(roi_h)) * height)))
    return x1, y1, x2, y2


def detect_motion_candidates(
    previous: np.ndarray,
    current: np.ndarray,
    roi: tuple[float, float, float, float],
    threshold: int,
    min_area: float,
    max_area: float,
    max_detections: int = 4,
) -> list[Detection]:
    """Return bounded frame-difference regions, never verified people."""
    if previous.shape != current.shape or previous.ndim < 2 or current.ndim < 2:
        return []
    height, width = previous.shape[:2]
    x1, y1, x2, y2 = _roi_bounds(roi, width, height)
    before = cv2.cvtColor(previous[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    after = cv2.cvtColor(current[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    changed = cv2.absdiff(before, after)
    mask = (changed > max(1, int(threshold))).astype(np.uint8) * 255
    if not cv2.countNonZero(mask):
        return []
    kernel = np.ones((3, 3), dtype=np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    frame_area = float(max(1, width * height))
    scene_median = float(np.median(after))
    detections: list[tuple[float, Detection]] = []
    for contour in contours:
        area = float(cv2.contourArea(contour)) / frame_area
        if area < max(0.0001, float(min_area)) or area > float(max_area):
            continue
        bx, by, bw, bh = cv2.boundingRect(contour)
        aspect = bw / max(1, bh)
        if aspect < 0.18 or aspect > 5.5:
            continue
        # A moving blob leaves both an old (now background) and a new (current
        # foreground) difference region. Ranking by how far the current region
        # sits from the scene median favours the live candidate over the trail.
        region_mean = float(cv2.mean(after[by : by + bh, bx : bx + bw])[0])
        novelty = abs(region_mean - scene_median) / 255.0
        rank = area + 0.5 * novelty
        bbox = (
            (x1 + bx) / width,
            (y1 + by) / height,
            (x1 + bx + bw) / width,
            (y1 + by + bh) / height,
        )
        centroid = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
        score = min(1.0, rank / max(1e-6, float(min_area) * 5.0))
        detections.append((rank, Detection(bbox=bbox, centroid=centroid, score=score)))
    detections.sort(key=lambda item: item[0], reverse=True)
    return [detection for _, detection in detections[: max(0, max_detections)]]


class MotionCandidateTracker:
    """Associate motion candidates over time and emit line-crossing evidence."""

    def __init__(
        self,
        line: CrossingLine | None = None,
        *,
        max_distance: float = 0.22,
        max_misses: int = 6,
        history: int = 12,
        min_side_samples: int = 2,
        min_travel: float = 0.06,
        rearm_seconds: float = 3.0,
    ) -> None:
        self.line = line or CrossingLine()
        self.max_distance = max(0.02, float(max_distance))
        self.max_misses = max(0, int(max_misses))
        self.history = max(2, int(history))
        self.min_side_samples = max(1, int(min_side_samples))
        self.min_travel = max(0.01, float(min_travel))
        self.rearm_seconds = max(0.0, float(rearm_seconds))
        self.reset()

    def reset(self) -> None:
        self._tracks: list[_Track] = []
        self._next_id = 1

    def _purge(self, now: float) -> None:
        horizon = max(2.0, float(self.max_misses))
        self._tracks = [
            track
            for track in self._tracks
            if track.misses <= self.max_misses and now - track.last_seen <= horizon
        ]

    @staticmethod
    def _distance(a: tuple[float, float], b: tuple[float, float]) -> float:
        return float(np.hypot(a[0] - b[0], a[1] - b[1]))

    def _origin(
        self, track: _Track, side: str
    ) -> Optional[tuple[float, tuple[float, float]]]:
        for sample_time, centroid, sample_side in reversed(track.history):
            if sample_side == side:
                return sample_time, centroid
        return None

    def _confidence(
        self,
        track: _Track,
        detection: Detection,
        prior_samples: int,
        new_samples: int,
        travel: float,
        started_at: float,
        now: float,
    ) -> float:
        side_score = min(1.0, min(prior_samples, new_samples) / self.min_side_samples)
        travel_score = min(1.0, travel / max(1e-6, self.min_travel * 3.0))
        elapsed = max(1e-6, now - started_at)
        tempo_score = min(1.0, max(0.0, 6.0 - elapsed) / 6.0)
        score = (
            0.40 * side_score
            + 0.35 * travel_score
            + 0.25 * self.line.alignment(detection.centroid)
        ) * (0.75 + 0.25 * tempo_score)
        return round(max(0.0, min(1.0, score)), 3)

    def update(
        self, detections: Iterable[Detection], now: float
    ) -> list[CrossingCandidate]:
        self._purge(now)
        available = list(detections)
        matched: set[int] = set()
        crossings: list[CrossingCandidate] = []

        for track in self._tracks:
            best_index = -1
            best_distance = self.max_distance
            for index, detection in enumerate(available):
                if index in matched:
                    continue
                distance = self._distance(track.centroid, detection.centroid)
                if distance <= best_distance:
                    best_index, best_distance = index, distance
            if best_index < 0:
                track.misses += 1
                continue
            matched.add(best_index)
            crossing = self._advance(track, available[best_index], now)
            if crossing is not None:
                crossings.append(crossing)

        for index, detection in enumerate(available):
            if index in matched:
                continue
            side = self.line.side(detection.centroid)
            track = _Track(
                track_id=self._next_id,
                centroid=detection.centroid,
                bbox=detection.bbox,
                side=side,
                side_samples={side: 1} if side else {},
                side_started_at=now if side else 0.0,
                last_seen=now,
            )
            self._next_id += 1
            track.history.append((now, detection.centroid, side))
            self._tracks.append(track)

        return crossings

    def _advance(
        self, track: _Track, detection: Detection, now: float
    ) -> Optional[CrossingCandidate]:
        previous_side = track.side
        side = self.line.side(detection.centroid)
        if side is None and track.pending_from is None and track.side is not None:
            # A real crossing at the watcher's 0.5 s poll rate spends several
            # frames inside the tolerance band before reaching the far side.
            # Count those frames toward the last confirmed side so origin
            # evidence survives. After a tentative transition, leave them
            # ignored so a brief poke cannot accumulate destination samples.
            side = track.side
        new_samples = 0

        if side is not None:
            if side == previous_side:
                track.side_samples[side] = track.side_samples.get(side, 0) + 1
            else:
                # Keep the origin side evidence alive until the destination side
                # has enough samples of its own. A brief poke across the line
                # that immediately retreats must not become a crossing.
                track.pending_from = previous_side
                track.pending_origin = (
                    self._origin(track, previous_side) if previous_side else None
                )
                track.pending_prior_samples = (
                    track.side_samples.get(previous_side, 0) if previous_side else 0
                )
                track.side = side
                track.side_samples = {side: 1}
                track.side_started_at = now
            new_samples = track.side_samples.get(side, 0)

        track.centroid = detection.centroid
        track.bbox = detection.bbox
        track.last_seen = now
        track.misses = 0
        track.history.append((now, detection.centroid, side))
        while len(track.history) > self.history:
            track.history.popleft()

        origin = track.pending_origin
        if (
            side is None
            or track.pending_from is None
            or origin is None
            or side == track.pending_from
            or new_samples < self.min_side_samples
            or track.pending_prior_samples < self.min_side_samples
            or now - track.last_emission < self.rearm_seconds
        ):
            return None

        travel = self._distance(origin[1], detection.centroid)
        if travel < self.min_travel:
            return None

        direction = (
            "ENTER" if (track.pending_from, side) == ("outside", "inside") else "EXIT"
        )
        confidence = self._confidence(
            track, detection, track.pending_prior_samples, new_samples,
            travel, track.side_started_at, now,
        )
        from_side = track.pending_from
        elapsed = max(0.0, now - origin[0])
        track.pending_from = None
        track.pending_origin = None
        track.pending_prior_samples = 0
        track.last_emission = now
        return CrossingCandidate(
            track_id=track.track_id,
            direction=direction,
            confidence=confidence,
            from_side=from_side,
            to_side=side,
            centroid=detection.centroid,
            bbox=detection.bbox,
            at=now,
            elapsed=elapsed,
        )

    def status(self) -> dict[str, Any]:
        return {
            "count": len(self._tracks),
            "tracks": [
                {
                    "id": track.track_id,
                    "centroid": [round(value, 4) for value in track.centroid],
                    "bbox": [round(value, 4) for value in track.bbox],
                    "side": track.side,
                    "side_samples": dict(track.side_samples),
                    "misses": track.misses,
                    "history": len(track.history),
                }
                for track in self._tracks
            ],
        }
