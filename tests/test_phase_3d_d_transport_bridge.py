"""Mocked Phase 3D-D collector transport bridge tests.

Every ADB interaction is represented by a mocked ``subprocess.Popen``. No
device is queried, no APK is built or installed, no instrumentation is run, and
no permission, display, gate or settings change is made.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from alan.config import PhoneSettings
from alan.core.events import EventBus
from alan.interfaces.types import utcnow
from alan.permissions.gate import PermissionGate
from alan.tools.phone import PhoneSafeEventBus, PhoneTools
from alan.tools.phone_autonomy import AUTONOMOUS_ACTIONS, PhoneControl, PhoneTaskExecutor, PhoneTaskTools
from alan.tools.phone_display_collector import MAX_PAYLOAD_BYTES
from alan.tools.phone_transport import PINNED_SERIAL, PhoneTransport
from alan.tools.registry import ToolRegistry

CORRELATION = "obs_phase3dd_mock_001"
DISPLAY_ID = 27
WIDTH = 720
HEIGHT = 1280
START = "__ALAN_COLLECTOR_JSON__"
END = "__ALAN_COLLECTOR_END__"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
ANDROID_ROOT = PROJECT_ROOT / "android" / "display-collector"
SECRET = "SuperSecretToken-9f4c"


def _proc(stdout: bytes = b"", stderr: bytes = b"", code: int = 0) -> MagicMock:
    proc = MagicMock()
    proc.communicate.return_value = (stdout, stderr)
    proc.returncode = code
    return proc


def _stamp(delta: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta)).isoformat()


def _bounds() -> dict[str, int]:
    return {"left": 100, "top": 200, "right": 300, "bottom": 260}


def _node(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "n1",
        "text": "Continue",
        "content_description": "",
        "resource_id": "com.example:id/continue_button",
        "class_name": "android.widget.Button",
        "password": False,
        "clickable": True,
        "enabled": True,
        "focused": False,
        "scrollable": False,
        "bounds": _bounds(),
        "children": [],
    }
    node.update(overrides)
    return node


def _observation(**overrides: Any) -> dict[str, Any]:
    observation: dict[str, Any] = {
        "protocol_version": 1,
        "correlation_id": CORRELATION,
        "captured_at": _stamp(),
        "display_id": DISPLAY_ID,
        "window_id": 101,
        "window_type": 1,
        "window_bounds": _bounds(),
        "display_width": WIDTH,
        "display_height": HEIGHT,
        "hierarchy": {
            "display_id": DISPLAY_ID,
            "correlation_id": CORRELATION,
            "captured_at": _stamp(),
            "node_count": 1,
            "truncated": False,
            "root": _node(),
        },
        "association_status": "VERIFIED",
        "collector_status": "OK",
    }
    observation.update(overrides)
    return observation


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocol_version": 1,
        "correlation_id": CORRELATION,
        "captured_at": _stamp(),
        "display_id": DISPLAY_ID,
        "display_width": WIDTH,
        "display_height": HEIGHT,
        "display_metrics_source": "DisplayManager",
        "windows_seen": [
            {"display_id": 0, "window_id": 1, "window_type": 1, "root_available": False},
            {"display_id": DISPLAY_ID, "window_id": 101, "window_type": 1, "root_available": True},
        ],
        "observations": [_observation()],
        "association_status": "VERIFIED",
        "collector_status": "OK",
    }
    payload.update(overrides)
    return payload


def _envelope(payload: dict[str, Any] | str) -> bytes:
    body = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return (
        b"INSTRUMENTATION_STATUS: class=com.alan.phone.displaycollector\n"
        + START.encode() + body.encode() + END.encode()
        + b"\nINSTRUMENTATION_STATUS_CODE: 0\n"
    )


class BridgeFakeTransport(PhoneTransport):
    """In-memory transport double for executor-level bridge checks."""

    def __init__(self, root: Path, *, display: int = DISPLAY_ID) -> None:
        super().__init__(adb_path=str(root / "adb.exe"))
        self.display = display
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.snapshot_calls = 0
        self.counter = 0
        self.fail_snapshot = False

    def _run(self, *args: object, timeout: float | None = None) -> bytes:  # type: ignore[override]
        raise AssertionError("ADB must not run in Phase 3D-D mocked tests")

    def _record(self, name: str, *args: object) -> dict[str, object]:
        self.calls.append((name, args))
        return {"ok": True, "display_id": self.display, "name": name}

    def capture_collector_snapshot(self, correlation_id: str | None = None) -> dict[str, Any]:
        self.snapshot_calls += 1
        if self.fail_snapshot:
            raise AssertionError("bridge should not have been called")
        payload = _payload(
            correlation_id=correlation_id or "obs_bridge_mock_1",
            observations=[_observation(correlation_id=correlation_id or "obs_bridge_mock_1")],
        )
        payload["hierarchy"] = payload["observations"][0]["hierarchy"]
        payload["hierarchy"]["correlation_id"] = payload["correlation_id"]
        validated = self.submit_collector_payload(
            payload,
            expected_correlation_id=payload["correlation_id"],
            expected_display_id=self.display,
        )
        return {
            "ok": True,
            "correlation_id": validated.correlation_id,
            "display_id": validated.display_id,
            "actionable": validated.actionable,
        }

    def state(self, *, correlation_id: str | None = None) -> dict[str, object]:
        return {
            "ok": True,
            "serial": PINNED_SERIAL,
            "hidden_display": self.display,
            "display_id": self.display,
            "virtual_display_required": True,
            "captured_at": _stamp(),
            "correlation_id": correlation_id or "obs_legacy",
        }

    def ui_tree(self, *, correlation_id: str | None = None) -> dict[str, object]:
        return {
            "kind": "window_tree",
            "display_id": self.display,
            "windows": [{"title": "Collector Window", "display_id": self.display, "attrs": ""}],
            "count": 1,
            "captured_at": _stamp(),
            "correlation_id": correlation_id or "obs_legacy",
        }

    def screenshot(
        self, path: str | None = None, *, correlation_id: str | None = None
    ) -> dict[str, object]:
        target = Path(path) if path else Path(self.adb_path.parent) / f"screen-{self.counter}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = f"fake-png-{self.counter}".encode()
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


class Phase3DDBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.adb = self.root / "adb.exe"
        self.adb.write_bytes(b"fake adb")

    def transport(self, **kwargs: object) -> PhoneTransport:
        return PhoneTransport(adb_path=str(self.adb), **kwargs)

    def patched_display(self, transport: PhoneTransport) -> MagicMock:
        display = MagicMock(return_value=DISPLAY_ID)
        transport.require_display = display  # type: ignore[method-assign]
        return display

    def assert_category(self, exc: BaseException, category: str) -> None:
        self.assertEqual(getattr(exc, "category", None), category, repr(exc))

    # -- invocation and protocol ------------------------------------------

    def test_snapshot_preflights_pinned_device_discovers_display_and_invokes_fixed_argv(self) -> None:
        transport = self.transport()
        responses = [
            _proc(b"device\n"),
            _proc((PINNED_SERIAL + "\n").encode()),
            _proc(b"CPH1938\n"),
            _proc(b'DisplayInfo{"scrcpy", displayId 27}\n'),
            _proc(_envelope(_payload())),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen", side_effect=responses) as popen:
            status = transport.capture_collector_snapshot(correlation_id=CORRELATION)

        self.assertEqual(popen.call_count, 5)
        for call in popen.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[:3], [str(self.adb), "-s", PINNED_SERIAL])
            self.assertIs(call.kwargs.get("shell"), False)
        instrument_argv = popen.call_args_list[-1].args[0]
        self.assertEqual(
            instrument_argv[3:],
            [
                "exec-out", "am", "instrument", "-w",
                "-e", "correlation_id", CORRELATION,
                "-e", "display_id", str(DISPLAY_ID),
                "-e", "class",
                "com.alan.phone.displaycollector.DisplayCollectorInstrumentationTest#collect",
                "com.alan.phone.displaycollector.test/androidx.test.runner.AndroidJUnitRunner",
            ],
        )
        self.assertEqual(status["correlation_id"], CORRELATION)
        self.assertEqual(status["display_id"], DISPLAY_ID)
        self.assertTrue(status["actionable"])

    def test_successful_snapshot_enqueues_only_validated_payload(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        payload = _payload()
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=_proc(_envelope(payload))):
            status = transport.capture_collector_snapshot(correlation_id=CORRELATION)
        queued = transport.take_collector_payload()
        self.assertIsNotNone(queued)
        self.assertEqual(queued.correlation_id, CORRELATION)  # type: ignore[union-attr]
        self.assertEqual(queued.display_id, DISPLAY_ID)  # type: ignore[union-attr]
        self.assertTrue(queued.actionable)  # type: ignore[union-attr]
        self.assertEqual(set(status), {"ok", "correlation_id", "display_id", "actionable"})

    def test_intake_accepts_expected_identity_arguments(self) -> None:
        transport = self.transport()
        validated = transport.submit_collector_payload(
            _payload(),
            expected_correlation_id=CORRELATION,
            expected_display_id=DISPLAY_ID,
        )
        self.assertEqual(validated.correlation_id, CORRELATION)
        self.assertEqual(validated.display_id, DISPLAY_ID)

    def test_intake_rejects_a_payload_for_another_observation(self) -> None:
        transport = self.transport()
        with self.assertRaises(Exception) as caught:
            transport.submit_collector_payload(
                _payload(),
                expected_correlation_id="obs_different",
                expected_display_id=DISPLAY_ID,
            )
        self.assert_category(caught.exception, "correlation_mismatch")

    def test_intake_rejects_a_payload_for_another_display(self) -> None:
        transport = self.transport()
        with self.assertRaises(Exception) as caught:
            transport.submit_collector_payload(
                _payload(),
                expected_correlation_id=CORRELATION,
                expected_display_id=99,
            )
        self.assert_category(caught.exception, "display_mismatch")

    # -- fail-closed bridge matrix ----------------------------------------

    def test_malformed_json_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope("{not json"))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "malformed_payload")

    def test_missing_output_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b"INSTRUMENTATION_STATUS_CODE: 0\n")):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "collector_no_output")

    def test_oversized_output_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        payload = _payload(padding="x" * MAX_PAYLOAD_BYTES)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope(payload))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "payload_too_large")

    def test_timeout_kills_the_instrumentation_process(self) -> None:
        transport = self.transport(collector_timeout=0.1)
        self.patched_display(transport)
        proc = _proc()
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["adb"], 0.1),
            (b"", b""),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=proc):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "timeout")
        proc.kill.assert_called_once()

    def test_disconnected_device_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b"", b"error: device offline\n", code=1)):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "disconnected")

    def test_wrong_serial_is_rejected_with_its_own_category(self) -> None:
        transport = self.transport()
        responses = [
            _proc(b"device\n"),
            _proc(b"OTHER_SERIAL\n"),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen", side_effect=responses):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "serial_mismatch")

    def test_collector_crash_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b"", b"INSTRUMENTATION_STATUS_CODE: -1\n", code=1)):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "collector_crash")

    def test_collector_unavailable_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b"", b"error: no instrumentation found\n", code=1)):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "collector_unavailable")

    def test_wrong_protocol_version_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope(_payload(protocol_version=2)))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "invalid_protocol")

    def test_correlation_mismatch_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        wrong = _payload(correlation_id="obs_other")
        wrong["observations"] = [_observation(correlation_id="obs_other")]
        wrong["hierarchy"] = wrong["observations"][0]["hierarchy"]
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope(wrong))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "correlation_mismatch")

    def test_conflicting_display_ids_are_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        conflict = _observation()
        conflict["hierarchy"]["display_id"] = 99
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope(_payload(observations=[conflict])))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "association_conflict")

    def test_stale_observation_is_rejected(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        stale = _stamp(-120)
        payload = _payload(
            captured_at=stale,
            observations=[_observation(captured_at=stale)],
        )
        payload["hierarchy"] = payload["observations"][0]["hierarchy"]
        payload["hierarchy"]["captured_at"] = stale
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope(payload))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "stale_observation")

    def test_full_queue_is_rejected_without_running_instrumentation(self) -> None:
        transport = self.transport()
        for index in range(4):
            corr = f"obs_queue_{index}"
            queue_payload = _payload(
                correlation_id=corr, observations=[_observation(correlation_id=corr)]
            )
            queue_payload["hierarchy"] = queue_payload["observations"][0]["hierarchy"]
            queue_payload["hierarchy"]["correlation_id"] = corr
            transport.submit_collector_payload(
                queue_payload,
                expected_correlation_id=corr,
                expected_display_id=DISPLAY_ID,
            )
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   side_effect=AssertionError("ADB must not run when the queue is full")):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "collector_queue_full")

    def test_raw_output_and_payload_text_are_never_exposed(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        raw = (
            b"INSTRUMENTATION_STATUS: debug=password=" + SECRET.encode()
            + b"\n" + START.encode() + json.dumps(_payload()).encode() + END.encode()
            + b"\nINSTRUMENTATION_STATUS_CODE: 0\n"
        )
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=_proc(raw)):
            status = transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assertNotIn(SECRET, str(status))
        self.assertNotIn("Continue", str(status))
        queued = transport.take_collector_payload()
        self.assertIsNotNone(queued)

    def test_credential_named_fields_are_rejected_before_validation(self) -> None:
        transport = self.transport()
        self.patched_display(transport)
        payload = _payload()
        payload["observations"][0]["hierarchy"]["root"]["credential"] = SECRET
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(_envelope(payload))):
            with self.assertRaises(Exception) as caught:
                transport.capture_collector_snapshot(correlation_id=CORRELATION)
        self.assert_category(caught.exception, "credential_leakage")
        self.assertNotIn(SECRET, str(caught.exception))

    # -- executor integration ---------------------------------------------

    def harness(self, *, bridge_enabled: bool) -> SimpleNamespace:
        bus = PhoneSafeEventBus()
        gate = PermissionGate(auto_confirm=True)
        control = PhoneControl()
        transport = BridgeFakeTransport(self.root / "screens")
        settings = PhoneSettings(
            enabled=True,
            adb_path=str(self.root / "adb.exe"),
            logging_enabled=False,
            autonomy_enabled=True,
            collector_bridge_enabled=bridge_enabled,
        )
        phone = PhoneTools(settings, transport=transport, bus=bus, log_path=self.root / "phone.log")
        registry = ToolRegistry(gate, bus=bus)
        registry.register_provider(phone)
        executor = PhoneTaskExecutor(
            registry, bus, settings, control,
            log_path=self.root / "phone-actions.jsonl",
            collector_transport=transport,
        )
        registry.register_provider(PhoneTaskTools(executor))
        return SimpleNamespace(
            bus=bus, gate=gate, control=control, transport=transport,
            registry=registry, executor=executor,
        )

    def invoke_tap(self, h: SimpleNamespace) -> dict[str, Any]:
        result = h.registry.invoke("phone.task", {
            "goal": "phase 3d d mocked bridge verification",
            "steps": [{"tool": "phone.tap", "arguments": {"x": 200, "y": 230}}],
        })
        output = getattr(result, "output", None)
        self.assertIsInstance(output, dict, result)
        return output  # type: ignore[return-value]

    def test_bridge_is_disabled_by_default(self) -> None:
        self.assertIs(getattr(PhoneSettings(), "collector_bridge_enabled", None), False)

    def test_executor_captures_a_snapshot_for_each_empty_observation_cycle(self) -> None:
        # One action consumes two observations: pre-action grounding and
        # post-action verification. Each empty cycle invokes the bridge once.
        h = self.harness(bridge_enabled=True)
        result = self.invoke_tap(h)
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")
        self.assertEqual(h.transport.snapshot_calls, 2)
        self.assertEqual([call[0] for call in h.transport.calls], ["tap"])

    def test_executor_reuses_existing_queued_payloads_without_calling_bridge(self) -> None:
        h = self.harness(bridge_enabled=True)
        h.transport.fail_snapshot = True
        for index, correlation in enumerate((CORRELATION, "obs_phase3dd_mock_002")):
            payload = _payload(
                correlation_id=correlation,
                observations=[_observation(correlation_id=correlation)],
            )
            payload["hierarchy"] = payload["observations"][0]["hierarchy"]
            payload["hierarchy"]["correlation_id"] = correlation
            h.transport.submit_collector_payload(
                payload, expected_correlation_id=correlation, expected_display_id=DISPLAY_ID
            )
        result = self.invoke_tap(h)
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")
        self.assertEqual(h.transport.snapshot_calls, 0)

    def test_executor_bridge_flag_does_not_change_allowed_actions(self) -> None:
        self.assertEqual(
            AUTONOMOUS_ACTIONS,
            frozenset({"phone.tap", "phone.swipe", "phone.open_app", "phone.back", "phone.key"}),
        )

    def test_executor_accepts_all_bridge_failure_categories(self) -> None:
        for category in (
            "collector_unavailable", "collector_no_output", "collector_crash",
            "collector_queue_full", "credential_leakage", "serial_mismatch",
            "invalid_protocol", "malformed_payload", "payload_too_large",
            "correlation_mismatch", "association_conflict", "stale_observation",
            "sensitive_screen",
        ):
            with self.subTest(category=category):
                self.assertEqual(PhoneTaskExecutor._category(category), category)

    # -- Android source scaffolding ---------------------------------------

    def test_android_module_has_build_scaffolding(self) -> None:
        required = [
            ANDROID_ROOT / "settings.gradle",
            ANDROID_ROOT / "build.gradle",
            ANDROID_ROOT / "gradle.properties",
            ANDROID_ROOT / "gradlew",
            ANDROID_ROOT / "gradlew.bat",
            ANDROID_ROOT / "gradle" / "wrapper" / "gradle-wrapper.properties",
            ANDROID_ROOT / "gradle" / "wrapper" / "gradle-wrapper.jar",
            ANDROID_ROOT / "app" / "build.gradle",
            ANDROID_ROOT / "app" / "src" / "main" / "AndroidManifest.xml",
            ANDROID_ROOT / "app" / "src" / "androidTest" / "java" / "com" / "alan"
                / "phone" / "displaycollector" / "DisplayCollectorInstrumentationTest.java",
            ANDROID_ROOT / ".gitignore",
        ]
        for path in required:
            with self.subTest(path=str(path)):
                self.assertTrue(path.is_file(), f"missing {path}")

    def test_app_build_targets_api_30_and_the_existing_collector_source(self) -> None:
        text = (ANDROID_ROOT / "app" / "build.gradle").read_text(encoding="utf-8")
        self.assertIn("minSdk 30", text)
        self.assertIn("compileSdk 34", text)
        self.assertIn("../src/main/java", text)
        self.assertIn("androidx.test:runner", text)
        self.assertIn("androidx.test.runner.AndroidJUnitRunner", text)

    def test_manifest_declares_only_the_fixed_instrumentation_runner(self) -> None:
        text = (ANDROID_ROOT / "app" / "src" / "main" / "AndroidManifest.xml").read_text(
            encoding="utf-8"
        )
        self.assertIn("com.alan.phone.displaycollector", text)
        self.assertIn("androidx.test.runner.AndroidJUnitRunner", text)

    def test_instrumentation_host_emits_only_the_bounded_json_envelope(self) -> None:
        text = (ANDROID_ROOT / "app" / "src" / "androidTest" / "java" / "com" / "alan"
                / "phone" / "displaycollector" / "DisplayCollectorInstrumentationTest.java").read_text(
            encoding="utf-8"
        )
        self.assertIn("collectJson", text)
        self.assertIn("correlation_id", text)
        self.assertIn("display_id", text)
        self.assertIn(START, text)
        self.assertIn(END, text)
        self.assertNotIn("uiautomator dump", text)


if __name__ == "__main__":
    unittest.main()
