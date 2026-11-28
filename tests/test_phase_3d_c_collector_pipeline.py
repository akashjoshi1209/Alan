"""Mocked Phase 3D-C integration tests for the display collector pipeline.

Every payload is an in-memory JSON dict and every transport operation is faked.
No ADB command, APK install, instrumentation run, device setting change,
permission grant, display manipulation or physical action occurs here.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from alan.config import PhoneSettings
from alan.core.events import EventBus
from alan.interfaces.types import utcnow
from alan.permissions.gate import PermissionGate
from alan.tools.phone import PhoneSafeEventBus, PhoneTools
from alan.tools.phone_autonomy import AUTONOMOUS_ACTIONS, PhoneControl, PhoneTaskExecutor, PhoneTaskTools
from alan.tools.phone_display_collector import (
    MAX_PAYLOAD_BYTES,
    DisplayCollectorError,
)
from alan.tools.phone_transport import PhoneTransport
from alan.tools.registry import ToolRegistry

CORRELATION = "obs_phase3dc_mock_001"
SECOND_CORRELATION = "obs_phase3dc_mock_002"
DISPLAY_ID = 27
PHYSICAL_DISPLAY_ID = 0
WIDTH = 720
HEIGHT = 1280
POINT = (200, 230)


def _stamp(delta: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta)).isoformat()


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
    root: Any,
    captured_at: str,
    *,
    correlation_id: str = CORRELATION,
    display_id: int = DISPLAY_ID,
) -> dict[str, Any]:
    return {
        "display_id": display_id,
        "correlation_id": correlation_id,
        "captured_at": captured_at,
        "node_count": 1,
        "truncated": False,
        "root": root,
    }


def _observation(
    *,
    correlation_id: str = CORRELATION,
    captured_at: str | None = None,
    display_id: int = DISPLAY_ID,
    root: Any = "default",
    association: str = "VERIFIED",
    collector: str = "OK",
    hierarchy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stamp = captured_at or _stamp()
    if root == "default":
        root = _node()
    if hierarchy is None:
        hierarchy = _hierarchy(
            root, stamp, correlation_id=correlation_id, display_id=display_id
        )
    return {
        "protocol_version": 1,
        "correlation_id": correlation_id,
        "captured_at": stamp,
        "display_id": display_id,
        "window_id": 101,
        "window_type": 1,
        "window_bounds": _bounds(),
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
    correlation_id: str = CORRELATION,
    captured_at: str | None = None,
    display_id: int = DISPLAY_ID,
    observations: list[dict[str, Any]] | None = None,
    association: str = "VERIFIED",
    collector: str = "OK",
    windows_seen: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    stamp = captured_at or _stamp()
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "correlation_id": correlation_id,
        "captured_at": stamp,
        "display_id": display_id,
        "display_width": WIDTH,
        "display_height": HEIGHT,
        "display_metrics_source": "DisplayManager",
        "windows_seen": _windows_seen() if windows_seen is None else windows_seen,
        "observations": [_observation(
            correlation_id=correlation_id,
            captured_at=stamp,
            display_id=display_id,
        )] if observations is None else observations,
        "association_status": association,
        "collector_status": collector,
    }
    payload.update(overrides)
    return payload


class CollectorFakeTransport(PhoneTransport):
    """In-memory PhoneTransport double. It never starts an ADB subprocess."""

    def __init__(self, root: Path, *, display: int = DISPLAY_ID) -> None:
        super().__init__(adb_path=str(root / "adb.exe"))
        self.display = display
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.ui_tree_calls = 0
        self.counter = 0
        self.sensitive_title: str | None = None

    def _run(self, *args: object, timeout: float | None = None) -> bytes:  # type: ignore[override]
        raise AssertionError("ADB must not run in Phase 3D-C mocked tests")

    def _record(self, name: str, *args: object) -> dict[str, object]:
        self.calls.append((name, args))
        return {"ok": True, "display_id": self.display, "name": name}

    def state(self, *, correlation_id: str | None = None) -> dict[str, object]:
        return {
            "ok": True,
            "serial": "QCAENF75C65P8SPB",
            "hidden_display": self.display,
            "display_id": self.display,
            "virtual_display_required": True,
            "captured_at": _stamp(),
            "correlation_id": correlation_id or "obs_legacy",
        }

    def ui_tree(self, *, correlation_id: str | None = None) -> dict[str, object]:
        self.ui_tree_calls += 1
        return {
            "kind": "window_tree",
            "display_id": self.display,
            "windows": [{
                "title": self.sensitive_title or "Collector Window",
                "display_id": self.display,
                "attrs": "",
            }],
            "count": 1,
            "captured_at": _stamp(),
            "correlation_id": correlation_id or "obs_legacy",
        }

    def screenshot(
        self, path: str | None = None, *, correlation_id: str | None = None
    ) -> dict[str, object]:
        target = Path(path) if path else Path(self.adb_path.parent) / f"screen-{self.counter}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = f"fake-png-{self.counter}".encode("utf-8")
        target.write_bytes(payload)
        self.counter += 1
        return {
            "path": str(target),
            "display_id": self.display,
            "bytes": len(payload),
            "format": "png",
            "captured_at": _stamp(),
            "correlation_id": correlation_id or "obs_legacy",
            "width": WIDTH,
            "height": HEIGHT,
        }

    def tap(self, x: int, y: int) -> dict[str, object]:
        return self._record("tap", x, y)

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300
    ) -> dict[str, object]:
        return self._record("swipe", x1, y1, x2, y2, duration_ms)

    def back(self) -> dict[str, object]:
        return self._record("back")

    def key(self, name: str) -> dict[str, object]:
        return self._record("key", name)

    def open_app(self, package: str) -> dict[str, object]:
        return self._record("open_app", package)

    def close(self) -> None:
        return None


class Phase3DCCollectorPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def harness(self, *, autonomy_enabled: bool = True) -> SimpleNamespace:
        bus = PhoneSafeEventBus()
        gate = PermissionGate(auto_confirm=True)
        control = PhoneControl()
        transport = CollectorFakeTransport(self.root / "screens")
        settings = PhoneSettings(
            enabled=True,
            adb_path=str(self.root / "adb.exe"),
            logging_enabled=False,
            autonomy_enabled=autonomy_enabled,
        )
        phone = PhoneTools(settings, transport=transport, bus=bus, log_path=self.root / "phone.log")
        registry = ToolRegistry(gate, bus=bus)
        registry.register_provider(phone)
        executor = PhoneTaskExecutor(
            registry,
            bus,
            settings,
            control,
            log_path=self.root / "phone-actions.jsonl",
            collector_transport=transport,
        )
        registry.register_provider(PhoneTaskTools(executor))
        return SimpleNamespace(
            bus=bus, gate=gate, control=control, transport=transport,
            phone=phone, registry=registry, executor=executor,
        )

    @staticmethod
    def steps(*items: dict[str, Any]) -> list[dict[str, Any]]:
        return list(items)

    @classmethod
    def tap_step(cls) -> dict[str, Any]:
        return {"tool": "phone.tap", "arguments": {"x": POINT[0], "y": POINT[1]}}

    def submit(self, h: SimpleNamespace, payload: Any) -> Any:
        return h.transport.submit_collector_payload(payload)

    def invoke(self, h: SimpleNamespace, steps: list[dict[str, Any]]) -> dict[str, Any]:
        result = h.registry.invoke("phone.task", {
            "goal": "phase 3d c mocked verification",
            "steps": steps,
        })
        payload = getattr(result, "output", None)
        self.assertIsInstance(payload, dict, result)
        return payload  # type: ignore[return-value]

    def assert_blocked(self, result: dict[str, Any], reason: str) -> None:
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], reason)
        self.assertEqual(result["action_count"], 0)

    # -- complete valid pipeline ------------------------------------------

    def test_complete_valid_pipeline_taps_only_after_collector_grounding(self) -> None:
        h = self.harness()
        first = self.submit(h, _payload())
        second = self.submit(h, _payload(
            correlation_id=SECOND_CORRELATION,
            root=_node(element_id="n2"),
        ))
        self.assertTrue(first.actionable)
        self.assertTrue(second.actionable)
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")
        self.assertEqual(result["action_count"], 1)
        self.assertEqual([call[0] for call in h.transport.calls], ["tap"])
        self.assertEqual(h.transport.calls[0][1], POINT)

    def test_multiple_displays_and_hidden_window_are_diagnostic_metadata(self) -> None:
        h = self.harness()
        validated = self.submit(h, _payload(windows_seen=_windows_seen()))
        self.assertEqual(
            {item["display_id"] for item in validated.diagnostic_windows},
            {PHYSICAL_DISPLAY_ID, DISPLAY_ID},
        )
        self.assertTrue(validated.actionable)
        self.assertEqual(validated.hierarchy["associated_display_id"], DISPLAY_ID)

    def test_successful_mock_post_action_verification_consumes_two_correlations(self) -> None:
        h = self.harness()
        self.submit(h, _payload())
        self.submit(h, _payload(correlation_id=SECOND_CORRELATION, root=_node(element_id="n2")))
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")
        self.assertEqual(h.transport.counter, 2)
        self.assertIsNone(h.transport.take_collector_payload())

    # -- fail-closed validation matrix ------------------------------------

    def test_wrong_target_display_is_blocked_before_action(self) -> None:
        h = self.harness()
        self.submit(h, _payload(display_id=7, observations=[
            _observation(display_id=7)
        ]))
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "observation_mismatch")
        self.assertEqual(h.transport.calls, [])

    def test_conflicting_hierarchy_display_is_rejected(self) -> None:
        h = self.harness()
        observation = _observation(hierarchy=_hierarchy(
            _node(), _stamp(), display_id=99
        ))
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(observations=[observation]))
        self.assertEqual(caught.exception.category, "association_conflict")

    def test_conflicting_correlation_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(observations=[
                _observation(correlation_id="obs_other")
            ]))
        self.assertEqual(caught.exception.category, "correlation_mismatch")

    def test_missing_association_metadata_is_diagnostic_only(self) -> None:
        h = self.harness()
        validated = self.submit(h, _payload(association="UNVERIFIED"))
        self.assertFalse(validated.actionable)
        self.assertTrue(all(
            element["bounds"] is None for element in validated.hierarchy["elements"]
        ))
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "observation_unavailable")
        self.assertEqual(h.transport.calls, [])

    def test_invalid_correlation_shape_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(correlation_id="not-an-observation-id"))
        self.assertEqual(caught.exception.category, "missing_correlation_id")

    def test_stale_timestamp_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(captured_at=_stamp(-30)))
        self.assertEqual(caught.exception.category, "stale_observation")

    def test_invalid_dimensions_are_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(display_width=0))
        self.assertEqual(caught.exception.category, "invalid_display")

    def test_malformed_hierarchy_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(observations=[
                _observation(root="not-a-node")
            ]))
        self.assertEqual(caught.exception.category, "invalid_hierarchy")

    def test_oversized_payload_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(padding="x" * MAX_PAYLOAD_BYTES))
        self.assertEqual(caught.exception.category, "payload_too_large")

    def test_password_or_sensitive_screen_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(observations=[
                _observation(root=_node(text="Enter password"))
            ]))
        self.assertEqual(caught.exception.category, "sensitive_screen")
        with self.assertRaises(DisplayCollectorError) as caught_password:
            self.submit(h, _payload(observations=[
                _observation(root=_node(password=True))
            ]))
        self.assertEqual(caught_password.exception.category, "sensitive_screen")

    def test_unsupported_collector_is_diagnostic_only(self) -> None:
        h = self.harness()
        validated = self.submit(h, _payload(
            observations=[],
            windows_seen=[],
            association="UNAVAILABLE",
            collector="UNSUPPORTED_API",
        ))
        self.assertFalse(validated.actionable)
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "observation_unavailable")
        self.assertEqual(h.transport.calls, [])

    def test_unverified_diagnostic_never_supplies_actionable_coordinates(self) -> None:
        h = self.harness()
        validated = self.submit(h, _payload(association="UNVERIFIED"))
        self.assertEqual(validated.hierarchy["elements"][0]["bounds"], None)
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "observation_unavailable")
        self.assertFalse(any(call[0] == "tap" for call in h.transport.calls))

    def test_wrong_protocol_version_is_rejected(self) -> None:
        h = self.harness()
        with self.assertRaises(DisplayCollectorError) as caught:
            self.submit(h, _payload(protocol_version=2))
        self.assertEqual(caught.exception.category, "invalid_protocol")

    # -- grounding policy --------------------------------------------------

    def test_ambiguous_grounding_blocks_action(self) -> None:
        h = self.harness()
        ambiguous_root = _node(children=[_node(element_id="n2")])
        self.submit(h, _payload(observations=[_observation(root=ambiguous_root)]))
        self.submit(h, _payload(
            correlation_id=SECOND_CORRELATION,
            root=_node(element_id="n2"),
        ))
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "observation_unavailable")
        self.assertEqual(h.transport.calls, [])

    def test_coordinates_outside_verified_display_are_blocked(self) -> None:
        h = self.harness()
        self.submit(h, _payload())
        self.submit(h, _payload(correlation_id=SECOND_CORRELATION, root=_node(element_id="n2")))
        result = self.invoke(h, self.steps({
            "tool": "phone.tap", "arguments": {"x": 7000, "y": 7000},
        }))
        self.assert_blocked(result, "invalid_argument")
        self.assertEqual(h.transport.calls, [])

    def test_coordinates_outside_verified_element_are_blocked(self) -> None:
        h = self.harness()
        self.submit(h, _payload())
        result = self.invoke(h, self.steps({
            "tool": "phone.tap", "arguments": {"x": 10, "y": 10},
        }))
        self.assert_blocked(result, "observation_unavailable")
        self.assertEqual(h.transport.calls, [])

    # -- transport availability and post-action verification -------------

    def test_missing_or_unavailable_collector_has_no_shell_fallback(self) -> None:
        h = self.harness()
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "observation_unavailable")
        self.assertEqual(h.transport.ui_tree_calls, 0)
        self.assertEqual(h.transport.calls, [])

    def test_no_action_when_post_action_observation_is_missing(self) -> None:
        h = self.harness()
        self.submit(h, _payload())
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "observation_unavailable")
        self.assertEqual(result["action_count"], 1)
        self.assertEqual([call[0] for call in h.transport.calls], ["tap"])

    def test_post_action_display_mismatch_blocks_next_action(self) -> None:
        h = self.harness()
        self.submit(h, _payload())
        self.submit(h, _payload(
            correlation_id=SECOND_CORRELATION,
            display_id=7,
            observations=[_observation(correlation_id=SECOND_CORRELATION, display_id=7)],
        ))
        result = self.invoke(h, self.steps(
            self.tap_step(), self.tap_step()
        ))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "observation_mismatch")
        self.assertEqual(result["action_count"], 1)
        self.assertEqual([call[0] for call in h.transport.calls], ["tap"])

    def test_sensitive_shell_ui_still_blocks_before_action(self) -> None:
        h = self.harness()
        h.transport.sensitive_title = "Payment confirmation"
        self.submit(h, _payload())
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "sensitive_ui")
        self.assertEqual(h.transport.calls, [])

    # -- existing executor safety regressions ----------------------------

    def test_autonomy_disabled_blocks_before_collector_observation(self) -> None:
        h = self.harness(autonomy_enabled=False)
        result = self.invoke(h, self.steps(self.tap_step()))
        self.assert_blocked(result, "autonomy_disabled")
        self.assertEqual(h.transport.ui_tree_calls, 0)

    def test_no_new_action_types_or_locate_tool(self) -> None:
        h = self.harness()
        self.assertEqual(
            set(AUTONOMOUS_ACTIONS),
            {"phone.tap", "phone.swipe", "phone.open_app", "phone.back", "phone.key"},
        )
        names = {spec.name for spec in h.registry.specs()}
        self.assertNotIn("phone.locate", names)

    def test_text_home_and_non_back_keys_remain_unavailable(self) -> None:
        h = self.harness()
        self.submit(h, _payload())
        result = self.invoke(h, self.steps(
            {"tool": "phone.text", "arguments": {"text": "hello"}},
            {"tool": "phone.home", "arguments": {}},
            {"tool": "phone.key", "arguments": {"name": "HOME"}},
        ))
        self.assert_blocked(result, "action_not_allowed")
        self.assertEqual(h.transport.calls, [])

    def test_collector_payload_is_not_an_autonomous_action(self) -> None:
        h = self.harness()
        self.assertNotIn("submit_collector_payload", AUTONOMOUS_ACTIONS)
        self.assertNotIn("take_collector_payload", AUTONOMOUS_ACTIONS)
        self.assertNotIn("collector_payload", AUTONOMOUS_ACTIONS)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
