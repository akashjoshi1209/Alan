"""Focused Phase 3D-B display-scoped collector tests.

All inputs are mocked JSON payloads. No ADB command, APK install, instrumentation
run, accessibility setting, permission change, display manipulation or device
action is performed. These tests prove the Python validation boundary and the
existing grounding seam only.
"""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from alan.tools.phone_display_collector import (
    ASSOCIATION_CONFLICT,
    HIERARCHY_TOO_LARGE,
    INVALID_DISPLAY,
    INVALID_PROTOCOL,
    MALFORMED_PAYLOAD,
    MAX_PAYLOAD_BYTES,
    MISSING_ROOT,
    OUT_OF_BOUNDS,
    PAYLOAD_TOO_LARGE,
    CORRELATION_MISMATCH,
    SENSITIVE_SCREEN,
    STALE_OBSERVATION,
    UNAVAILABLE_API,
    UNVERIFIED_ASSOCIATION,
    WINDOW_DISAPPEARED,
    DisplayCollectorError,
    validate_payload,
)
from alan.tools.phone_grounding import BLOCKED, VALIDATED, GroundingResolver

CORRELATION_ID = "obs_phase3db_mock_001"
DISPLAY_ID = 27
PHYSICAL_DISPLAY_ID = 0
WIDTH = 720
HEIGHT = 1280


def _stamp(delta_seconds: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).isoformat()


def _bounds() -> dict[str, int]:
    return {"left": 100, "top": 200, "right": 300, "bottom": 260}


def _node(
    *,
    element_id: str = "n1",
    text: str = "Continue",
    bounds: dict[str, int] | None = None,
    clickable: bool = True,
    password: bool = False,
    children: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": element_id,
        "text": text,
        "content_description": "",
        "resource_id": "com.example:id/continue_button",
        "class_name": "android.widget.Button",
        "password": password,
        "clickable": clickable,
        "enabled": True,
        "focused": False,
        "scrollable": False,
        "bounds": _bounds() if bounds is None else bounds,
        "children": children if children is not None else [],
    }


def _hierarchy(
    root: dict[str, Any] | None,
    captured_at: str,
    *,
    display_id: int = DISPLAY_ID,
    correlation_id: str = CORRELATION_ID,
    node_count: int = 1,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "display_id": display_id,
        "correlation_id": correlation_id,
        "captured_at": captured_at,
        "node_count": node_count,
        "truncated": truncated,
        "root": root,
    }


def _observation(
    *,
    root: dict[str, Any] | str | None = "default",
    association: str = "VERIFIED",
    collector: str = "OK",
    window_bounds: dict[str, int] | None | str = "default",
    hierarchy: dict[str, Any] | None = None,
    window_id: int = 101,
    window_type: int = 1,
) -> dict[str, Any]:
    captured_at = _stamp()
    if root == "default":
        root = _node()
    if window_bounds == "default":
        window_bounds = _bounds()
    if hierarchy is None:
        hierarchy = _hierarchy(root, captured_at)
    return {
        "protocol_version": 1,
        "correlation_id": CORRELATION_ID,
        "captured_at": captured_at,
        "display_id": DISPLAY_ID,
        "window_id": window_id,
        "window_type": window_type,
        "window_bounds": window_bounds,
        "display_width": WIDTH,
        "display_height": HEIGHT,
        "hierarchy": hierarchy,
        "association_status": association,
        "collector_status": collector,
    }


def _windows_seen() -> list[dict[str, Any]]:
    return [
        {"display_id": PHYSICAL_DISPLAY_ID, "window_id": 1, "window_type": 1,
         "root_available": False},
        {"display_id": DISPLAY_ID, "window_id": 101, "window_type": 1,
         "root_available": True},
    ]


def _payload(
    *,
    observations: list[dict[str, Any]] | None = None,
    association: str = "VERIFIED",
    collector: str = "OK",
    windows_seen: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "correlation_id": CORRELATION_ID,
        "captured_at": _stamp(),
        "display_id": DISPLAY_ID,
        "display_width": WIDTH,
        "display_height": HEIGHT,
        "display_metrics_source": "DisplayManager",
        "windows_seen": _windows_seen() if windows_seen is None else windows_seen,
        "observations": [_observation()] if observations is None else observations,
        "association_status": association,
        "collector_status": collector,
    }
    payload.update(overrides)
    return payload


def _resolve(validated: Any, target: str = "Continue") -> Any:
    resolver = GroundingResolver(clock=lambda: datetime.now(timezone.utc))
    return resolver.resolve(target, validated.to_observation_bundle())


class DisplayCollectorValidationTests(unittest.TestCase):
    """Fail-closed contract checks for the Python collector boundary."""

    def assert_rejected(self, category: str, payload: Any, **kwargs: Any) -> None:
        with self.assertRaises(DisplayCollectorError) as caught:
            validate_payload(payload, **kwargs)
        self.assertEqual(caught.exception.category, category)

    def test_multiple_displays_and_hidden_virtual_display(self) -> None:
        payload = _payload()
        validated = validate_payload(
            payload,
            expected_correlation_id=CORRELATION_ID,
            expected_display_id=DISPLAY_ID,
        )
        self.assertEqual(validated.display_id, DISPLAY_ID)
        self.assertEqual(
            {item["display_id"] for item in validated.diagnostic_windows},
            {PHYSICAL_DISPLAY_ID, DISPLAY_ID},
        )
        self.assertTrue(validated.actionable)
        self.assertEqual(validated.hierarchy["display_association"], "verified")
        self.assertEqual(validated.hierarchy["associated_display_id"], DISPLAY_ID)

    def test_unsupported_api_without_observations_is_diagnostic(self) -> None:
        payload = _payload(
            observations=[],
            windows_seen=[],
            association="UNAVAILABLE",
            collector="UNSUPPORTED_API",
        )
        validated = validate_payload(payload)
        self.assertFalse(validated.actionable)
        self.assertEqual(validated.rejection_category, UNAVAILABLE_API)
        self.assertEqual(validated.association_status, "UNAVAILABLE")
        self.assertEqual(validated.hierarchy["elements"], [])

    def test_missing_root_is_diagnostic_only(self) -> None:
        observation = _observation(root=None, hierarchy=_hierarchy(None, _stamp(), node_count=0))
        validated = validate_payload(_payload(observations=[observation]))
        self.assertFalse(validated.actionable)
        self.assertEqual(validated.rejection_category, MISSING_ROOT)
        self.assertEqual(validated.collector_status, "MISSING_ROOT")
        self.assertTrue(all(element["bounds"] is None for element in validated.hierarchy["elements"]))

    def test_disappearing_window_is_diagnostic_only(self) -> None:
        observation = _observation(
            root=None,
            collector="WINDOW_DISAPPEARED",
            association="UNVERIFIED",
            window_bounds=None,
            hierarchy=_hierarchy(None, _stamp(), node_count=0),
            window_id=0,
            window_type=0,
        )
        validated = validate_payload(
            _payload(
                observations=[observation],
                association="UNVERIFIED",
                collector="WINDOW_DISAPPEARED",
            )
        )
        self.assertFalse(validated.actionable)
        self.assertEqual(validated.rejection_category, WINDOW_DISAPPEARED)

    def test_invalid_display_id_rejected(self) -> None:
        payload = _payload(display_id=0, observations=[_observation()])
        self.assert_rejected(INVALID_DISPLAY, payload)

    def test_invalid_display_metrics_source_rejected(self) -> None:
        self.assert_rejected(INVALID_DISPLAY, _payload(display_metrics_source="shell"))

    def test_conflicting_hierarchy_metadata_is_not_actionable(self) -> None:
        observation = _observation()
        observation["hierarchy"]["display_id"] = PHYSICAL_DISPLAY_ID + 99
        validated = validate_payload(_payload(observations=[observation]))
        self.assertFalse(validated.actionable)
        self.assertEqual(validated.rejection_category, ASSOCIATION_CONFLICT)
        self.assertEqual(validated.association_status, "CONFLICT")
        self.assertTrue(all(element["bounds"] is None for element in validated.hierarchy["elements"]))
        result = _resolve(validated)
        self.assertEqual(result.status, BLOCKED)
        self.assertIsNone(result.bounds)
        self.assertIsNone(result.center)

    def test_stale_observation_rejected(self) -> None:
        future = datetime.now(timezone.utc) + timedelta(seconds=30)
        self.assert_rejected(STALE_OBSERVATION, _payload(), now=future)

    def test_correlation_mismatch_rejected(self) -> None:
        self.assert_rejected(
            CORRELATION_MISMATCH,
            _payload(),
            expected_correlation_id="obs_a_different_cycle",
        )

    def test_nested_correlation_mismatch_rejected(self) -> None:
        observation = _observation()
        observation["correlation_id"] = "obs_other"
        self.assert_rejected(CORRELATION_MISMATCH, _payload(observations=[observation]))

    def test_invalid_protocol_rejected(self) -> None:
        self.assert_rejected(INVALID_PROTOCOL, _payload(protocol_version=2))

    def test_malformed_payload_rejected(self) -> None:
        self.assert_rejected(MALFORMED_PAYLOAD, "{not valid json")

    def test_oversized_payload_rejected(self) -> None:
        self.assert_rejected(PAYLOAD_TOO_LARGE, "x" * (MAX_PAYLOAD_BYTES + 1))

    def test_oversized_hierarchy_rejected(self) -> None:
        children = [_node(element_id=f"n{index}", text="") for index in range(501)]
        root = _node(children=children)
        hierarchy = _hierarchy(root, _stamp(), node_count=502)
        payload = _payload(observations=[_observation(hierarchy=hierarchy)])
        self.assert_rejected(HIERARCHY_TOO_LARGE, payload)

    def test_out_of_bounds_element_rejected(self) -> None:
        root = _node(bounds={"left": 10, "top": 10, "right": WIDTH + 1, "bottom": 40})
        payload = _payload(observations=[_observation(root=root)])
        self.assert_rejected(OUT_OF_BOUNDS, payload)

    def test_password_text_is_redacted_and_screen_blocked(self) -> None:
        root = _node(text="hunter2-secret", password=True)
        payload = _payload(observations=[_observation(root=root)])
        with self.assertRaises(DisplayCollectorError) as caught:
            validate_payload(payload)
        self.assertEqual(caught.exception.category, SENSITIVE_SCREEN)
        self.assertNotIn("hunter2-secret", str(caught.exception))

    def test_sensitive_payment_screen_blocked(self) -> None:
        root = _node(text="Pay now")
        payload = _payload(observations=[_observation(root=root)])
        self.assert_rejected(SENSITIVE_SCREEN, payload)

    def test_unverified_observation_has_no_coordinates(self) -> None:
        observation = _observation(association="UNVERIFIED")
        payload = _payload(
            observations=[observation],
            association="UNVERIFIED",
            collector="OK",
        )
        validated = validate_payload(payload)
        self.assertFalse(validated.actionable)
        self.assertEqual(validated.rejection_category, UNVERIFIED_ASSOCIATION)
        self.assertTrue(all(element["bounds"] is None for element in validated.hierarchy["elements"]))
        self.assertNotIn("associated_display_id", validated.hierarchy)

        result = _resolve(validated)
        self.assertEqual(result.status, BLOCKED)
        self.assertIsNone(result.bounds)
        self.assertIsNone(result.center)
        for candidate in result.candidates:
            self.assertEqual(candidate.text, "")
            self.assertEqual(candidate.content_description, "")
            self.assertEqual(candidate.source, "structural_unverified")

    def test_verified_bounded_candidate_resolves(self) -> None:
        validated = validate_payload(_payload())
        self.assertTrue(validated.actionable)
        result = _resolve(validated)
        self.assertEqual(result.status, VALIDATED)
        self.assertEqual(result.bounds, (100, 200, 300, 260))
        self.assertEqual(result.center, (200, 230))
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.candidates[0].source, "structural")

    def test_payload_json_string_and_dict_agree(self) -> None:
        payload = _payload()
        raw = json.dumps(payload)
        as_text = validate_payload(raw)
        as_dict = validate_payload(copy.deepcopy(payload))
        self.assertEqual(as_text.hierarchy, as_dict.hierarchy)
        self.assertEqual(as_text.display_id, as_dict.display_id)


if __name__ == "__main__":
    unittest.main()
