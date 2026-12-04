"""Door Watch crossing-tracker tests.

These tests cover the person-*candidate* tracker that gates the VLM. The tracker
has no identity or face recognition: IDs are temporary track IDs only.
"""

from __future__ import annotations

import numpy as np

from alan.vision.person_tracker import (
    CrossingLine,
    Detection,
    MotionCandidateTracker,
    detect_motion_candidates,
)


def _line(**overrides) -> CrossingLine:
    values = dict(
        orientation="vertical",
        position=0.5,
        start=0.0,
        end=1.0,
        tolerance=0.05,
        inside_side="left",
    )
    values.update(overrides)
    return CrossingLine(**values)


def _detection(x: float, y: float = 0.5, *, w: float = 0.06, h: float = 0.24) -> Detection:
    return Detection(
        bbox=(x - w / 2, y - h / 2, x + w / 2, y + h / 2),
        centroid=(x, y),
        score=0.8,
    )


def _tracker(line: CrossingLine | None = None, **overrides) -> MotionCandidateTracker:
    values = dict(
        min_side_samples=2,
        max_distance=0.45,
        max_misses=3,
        min_travel=0.05,
        rearm_seconds=0.0,
        history=8,
    )
    values.update(overrides)
    return MotionCandidateTracker(line or _line(), **values)


def test_enter_requires_same_track_on_both_sides_of_the_line() -> None:
    tracker = _tracker()

    assert tracker.update([_detection(0.70)], 0.0) == []
    assert tracker.update([_detection(0.68)], 1.0) == []
    assert tracker.update([_detection(0.42)], 2.0) == []
    crossings = tracker.update([_detection(0.40)], 3.0)

    assert len(crossings) == 1
    assert crossings[0].direction == "ENTER"
    assert crossings[0].from_side == "outside"
    assert crossings[0].to_side == "inside"
    assert 0.0 < crossings[0].confidence <= 1.0


def test_exit_uses_trajectory_direction_not_a_single_image() -> None:
    tracker = _tracker()

    tracker.update([_detection(0.30)], 0.0)
    tracker.update([_detection(0.32)], 1.0)
    tracker.update([_detection(0.65)], 2.0)
    crossings = tracker.update([_detection(0.70)], 3.0)

    assert [crossing.direction for crossing in crossings] == ["EXIT"]
    assert crossings[0].from_side == "inside"
    assert crossings[0].to_side == "outside"


def test_calibrated_line_tracks_the_observed_samsung_exit_and_enter_paths() -> None:
    # Centroids from the reversed Samsung diagnostic. The old line missed them
    # because the crossing samples sat below its y=0.35 start and inside the
    # x=0.78 tolerance band.
    line = _line(position=0.70, start=0.20, end=0.90, tolerance=0.04)
    tracker = _tracker(line)
    crossings = []

    for index, (x, y) in enumerate(
        ((0.8648, 0.3854), (0.8055, 0.4688), (0.7398, 0.4042),
         (0.6312, 0.7937), (0.5813, 0.5510))
    ):
        crossings.extend(tracker.update([_detection(x, y)], float(index)))

    assert [crossing.direction for crossing in crossings] == ["ENTER"]
    assert crossings[0].from_side == "outside"
    assert crossings[0].to_side == "inside"

    crossings.clear()
    for index, (x, y) in enumerate(
        ((0.5813, 0.5510), (0.6312, 0.7937), (0.7398, 0.4042),
         (0.8055, 0.4688), (0.8648, 0.3854)),
        start=5,
    ):
        crossings.extend(tracker.update([_detection(x, y)], float(index)))

    assert [crossing.direction for crossing in crossings] == ["EXIT"]
    assert crossings[0].from_side == "inside"
    assert crossings[0].to_side == "outside"


def test_deadband_samples_keep_origin_evidence_for_exit() -> None:
    # Live 0.5 s polls saw the origin side only once before the candidate sat in
    # the x=0.66..0.74 deadband. Those polls must still count as inside evidence
    # so a real exit keeps min_side_samples=2 instead of being silently dropped.
    tracker = _tracker(_line(position=0.70, start=0.20, end=0.90, tolerance=0.04))

    assert tracker.update([_detection(0.60)], 0.0) == []
    assert tracker.update([_detection(0.68)], 0.5) == []
    assert tracker.update([_detection(0.82)], 1.0) == []
    crossings = tracker.update([_detection(0.78)], 1.5)

    assert [crossing.direction for crossing in crossings] == ["EXIT"]
    assert crossings[0].from_side == "inside"
    assert crossings[0].to_side == "outside"


def test_deadband_samples_keep_origin_evidence_for_enter() -> None:
    tracker = _tracker(_line(position=0.70, start=0.20, end=0.90, tolerance=0.04))

    assert tracker.update([_detection(0.80)], 0.0) == []
    assert tracker.update([_detection(0.72)], 0.5) == []
    assert tracker.update([_detection(0.60)], 1.0) == []
    crossings = tracker.update([_detection(0.55)], 1.5)

    assert [crossing.direction for crossing in crossings] == ["ENTER"]
    assert crossings[0].from_side == "outside"
    assert crossings[0].to_side == "inside"


def test_deadband_samples_after_tentative_crossing_stay_silent() -> None:
    # Once a track has poked past the tolerance band, a retreat through the
    # deadband must not be counted as a second confirmed destination sample.
    tracker = _tracker(_line(position=0.70, start=0.20, end=0.90, tolerance=0.04))

    for index, x in enumerate((0.60, 0.68, 0.82, 0.68, 0.60)):
        assert tracker.update([_detection(x)], index * 0.5) == []


def test_horizontal_line_supports_a_top_inside_mapping() -> None:
    tracker = _tracker(_line(orientation="horizontal", position=0.5, inside_side="top"))

    tracker.update([_detection(0.5, y=0.70)], 0.0)
    tracker.update([_detection(0.5, y=0.68)], 1.0)
    tracker.update([_detection(0.5, y=0.40)], 2.0)
    crossings = tracker.update([_detection(0.5, y=0.35)], 3.0)

    assert [crossing.direction for crossing in crossings] == ["ENTER"]


def test_door_movement_on_one_side_never_becomes_a_crossing() -> None:
    tracker = _tracker()

    for index, x in enumerate((0.70, 0.62, 0.68, 0.72, 0.60)):
        assert tracker.update([_detection(x)], float(index)) == []


def test_approach_and_retreat_without_crossing_stays_silent() -> None:
    tracker = _tracker()

    for index, x in enumerate((0.70, 0.58, 0.70, 0.75)):
        assert tracker.update([_detection(x)], float(index)) == []


def test_standing_near_the_line_without_a_prior_side_is_silent() -> None:
    tracker = _tracker()

    for index in range(5):
        assert tracker.update([_detection(0.48 + index * 0.001)], float(index)) == []


def test_ambiguous_movement_inside_the_line_tolerance_is_silent() -> None:
    tracker = _tracker()

    for index, x in enumerate((0.70, 0.66, 0.52, 0.50, 0.48, 0.55, 0.70)):
        assert tracker.update([_detection(x)], float(index)) == []


def test_temporary_occlusion_keeps_the_same_temporary_track_id() -> None:
    tracker = _tracker(max_misses=3)
    tracker.update([_detection(0.70)], 0.0)
    track_id = tracker.status()["tracks"][0]["id"]
    tracker.update([_detection(0.66)], 1.0)

    assert tracker.update([], 2.0) == []
    tracker.update([_detection(0.42)], 3.0)
    crossings = tracker.update([_detection(0.40)], 4.0)

    assert len(crossings) == 1
    assert crossings[0].track_id == track_id


def test_multiple_candidates_produce_independent_crossings() -> None:
    tracker = _tracker()

    assert tracker.update(
        [_detection(0.70, 0.30), _detection(0.30, 0.70)], 0.0
    ) == []
    assert tracker.update(
        [_detection(0.68, 0.30), _detection(0.32, 0.70)], 1.0
    ) == []
    assert tracker.update(
        [_detection(0.42, 0.30), _detection(0.60, 0.70)], 2.0
    ) == []
    crossings = tracker.update(
        [_detection(0.40, 0.30), _detection(0.68, 0.70)], 3.0
    )

    assert {crossing.direction for crossing in crossings} == {"ENTER", "EXIT"}
    assert crossings[0].track_id != crossings[1].track_id


def test_repeated_crossings_rearm_after_dwelling_on_the_new_side() -> None:
    tracker = _tracker()
    crossings = []

    for index, x in enumerate((0.70, 0.68, 0.42, 0.40, 0.30)):
        crossings.extend(tracker.update([_detection(x)], float(index)))
    for index, x in enumerate((0.32, 0.65, 0.70, 0.72), start=5):
        crossings.extend(tracker.update([_detection(x)], float(index)))

    assert [crossing.direction for crossing in crossings] == ["ENTER", "EXIT"]


def test_rearm_suppresses_a_duplicate_event_for_one_crossing() -> None:
    tracker = _tracker(rearm_seconds=5.0)
    crossings = []

    for index, x in enumerate((0.70, 0.68, 0.42, 0.40, 0.70, 0.72)):
        crossings.extend(tracker.update([_detection(x)], float(index)))

    assert len(crossings) == 1
    assert crossings[0].direction == "ENTER"


def test_tracker_status_exposes_temporary_tracks_without_identity() -> None:
    tracker = _tracker()
    tracker.update([_detection(0.70)], 0.0)
    status = tracker.status()

    assert status["count"] == 1
    assert status["tracks"][0]["id"] == 1
    assert status["tracks"][0]["side"] == "outside"
    assert "identity" not in str(status).lower()
    assert "face" not in str(status).lower()


def test_frame_difference_finds_a_motion_candidate_bbox() -> None:
    previous = np.zeros((120, 160, 3), dtype=np.uint8)
    current = previous.copy()
    current[30:80, 130:150] = 255

    detections = detect_motion_candidates(
        previous, current, (0.0, 0.0, 1.0, 1.0), 32, 0.004, 0.35
    )

    assert len(detections) == 1
    assert 0.80 < detections[0].centroid[0] < 0.95
    assert 0.30 < detections[0].centroid[1] < 0.70


def test_identical_frames_produce_no_motion_candidates() -> None:
    frame = np.zeros((120, 160, 3), dtype=np.uint8)

    assert detect_motion_candidates(frame, frame, (0, 0, 1, 1), 32, 0.004, 0.35) == []
