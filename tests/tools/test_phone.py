"""Tests for the PhoneTools provider, permissions, logging and wiring.

The transport is faked here. These tests verify Alan-side contracts only; they
never claim that a physical phone was driven.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from alan.config import HOME, PhoneSettings, Settings, _apply_tables
from alan.core.events import EventBus, Events
from alan.interfaces.types import RiskLevel
from alan.permissions.gate import PermissionGate, Policy
from alan.tools.phone import PhoneSafeEventBus, PhoneTools, default_phone_log_path
from alan.tools.phone_transport import PhoneCommandError, PhoneDisplay
from alan.tools.registry import ToolRegistry

EXPECTED_TOOLS = {
    "phone.devices", "phone.state", "phone.screenshot", "phone.ui_tree",
    "phone.tap", "phone.swipe", "phone.text", "phone.key",
    "phone.open_app", "phone.home", "phone.back",
}
ACTION_TOOLS = {
    "phone.tap", "phone.swipe", "phone.text", "phone.key",
    "phone.open_app", "phone.home", "phone.back",
}


class FakeTransport:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.fail = fail
        self.closed = False
        self.display = PhoneDisplay(id=9, name="scrcpy")

    def _record(self, name: str, *args: object) -> dict[str, object]:
        self.calls.append((name, args))
        if self.fail is not None:
            raise self.fail
        return {"ok": True, "display_id": self.display.id, "name": name}

    def devices(self) -> dict[str, object]:
        return self._record("devices")

    def state(self, *, correlation_id: str | None = None) -> dict[str, object]:
        return self._record("state", correlation_id)

    def screenshot(
        self, path: str | None = None, *, correlation_id: str | None = None
    ) -> dict[str, object]:
        return self._record("screenshot", path, correlation_id)

    def ui_tree(self, *, correlation_id: str | None = None) -> dict[str, object]:
        return self._record("ui_tree", correlation_id)

    def tap(self, x: int, y: int) -> dict[str, object]:
        return self._record("tap", x, y)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> dict[str, object]:
        return self._record("swipe", x1, y1, x2, y2, duration_ms)

    def text(self, text: str) -> dict[str, object]:
        return self._record("text", text)

    def key(self, name: str) -> dict[str, object]:
        return self._record("key", name)

    def open_app(self, package: str) -> dict[str, object]:
        return self._record("open_app", package)

    def home(self) -> dict[str, object]:
        return self._record("home")

    def back(self) -> dict[str, object]:
        return self._record("back")

    def close(self) -> None:
        self.closed = True


class PhoneToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_path = Path(self.tmp.name) / "phone-tools.log"
        self.transport = FakeTransport()
        self.settings = PhoneSettings(
            enabled=True, adb_path=str(Path(self.tmp.name) / "adb.exe")
        )
        Path(self.settings.adb_path).write_bytes(b"fake adb")
        self.bus = EventBus()
        self.tools = PhoneTools(
            self.settings, transport=self.transport, bus=self.bus,
            log_path=self.log_path,
        )

    def make_registry(self, *, auto_confirm: bool = True,
                      gate: PermissionGate | None = None) -> ToolRegistry:
        if gate is None:
            gate = PermissionGate(auto_confirm=auto_confirm)
        registry = ToolRegistry(gate, bus=self.bus)
        registry.register_provider(self.tools)
        return registry

    # -- tool surface ----------------------------------------------------

    def test_provider_registers_exactly_the_phase1_tools(self) -> None:
        self.assertEqual({spec.name for spec in self.tools.tools()}, EXPECTED_TOOLS)
        self.assertNotIn("phone.locate", {spec.name for spec in self.tools.tools()})

    def test_tool_risk_and_permissions_follow_existing_policy(self) -> None:
        specs = {spec.name: spec for spec in self.tools.tools()}
        for name in EXPECTED_TOOLS - ACTION_TOOLS:
            self.assertEqual(specs[name].risk, RiskLevel.SAFE)
            self.assertEqual(specs[name].permissions, ("phone.observe",))
        for name in ACTION_TOOLS:
            self.assertEqual(specs[name].risk, RiskLevel.MEDIUM_RISK)
            self.assertEqual(specs[name].permissions, ("phone.act",))
            self.assertLessEqual(specs[name].timeout, 30.0)

    def test_available_reports_disabled_and_missing_adb(self) -> None:
        disabled = PhoneTools(PhoneSettings(enabled=False), transport=FakeTransport())
        self.assertFalse(disabled.available()[0])
        missing = PhoneTools(
            PhoneSettings(enabled=True, adb_path=str(Path(self.tmp.name) / "nope.exe")),
            transport=FakeTransport(),
        )
        ok, reason = missing.available()
        self.assertFalse(ok)
        self.assertIn("adb", reason.lower())

    def test_default_log_path_is_project_logs_phone_tools_log(self) -> None:
        self.assertEqual(default_phone_log_path(), HOME / "logs" / "phone-tools.log")

    # -- invocation and safety -------------------------------------------

    def test_observation_tool_returns_transport_result(self) -> None:
        result = self.make_registry().invoke("phone.state")
        self.assertTrue(result.ok)
        self.assertEqual(result.output["name"], "state")
        self.assertEqual(self.transport.calls[0][0], "state")
        # Backward compatible: no correlation id means no extra argument.
        self.assertEqual(self.transport.calls[0][1], (None,))

    def test_observation_tool_forwards_optional_correlation_id(self) -> None:
        result = self.make_registry().invoke(
            "phone.state", {"correlation_id": "obs-shared-1"}
        )
        self.assertTrue(result.ok)
        self.assertEqual(self.transport.calls[0], ("state", ("obs-shared-1",)))

    def test_all_observation_tools_accept_optional_correlation_id(self) -> None:
        registry = self.make_registry()
        for name in ("phone.state", "phone.ui_tree", "phone.screenshot"):
            result = registry.invoke(name, {"correlation_id": "obs-shared-2"})
            self.assertTrue(result.ok, name)
        self.assertEqual(
            [call[0] for call in self.transport.calls],
            ["state", "ui_tree", "screenshot"],
        )
        for call in self.transport.calls:
            self.assertIn("obs-shared-2", call[1])

    def test_action_requires_phone_act_permission(self) -> None:
        gate = PermissionGate()
        gate.set_policy(Policy(capability="phone.act", allow=False))
        result = self.make_registry(gate=gate).invoke("phone.tap", {"x": 1, "y": 2})
        self.assertFalse(result.ok)
        self.assertIn("permission denied", result.error or "")
        self.assertEqual(self.transport.calls, [])

    def test_action_needs_confirmation_when_not_auto_confirmed(self) -> None:
        gate = PermissionGate(auto_confirm=False)
        result = self.make_registry(gate=gate).invoke("phone.home")
        self.assertFalse(result.ok)
        self.assertIn("approval", result.error or "")
        self.assertEqual(self.transport.calls, [])

    def test_rate_limit_blocks_excess_actions(self) -> None:
        self.tools._max_actions_per_minute = 1
        registry = self.make_registry()
        first = registry.invoke("phone.tap", {"x": 1, "y": 2})
        second = registry.invoke("phone.tap", {"x": 3, "y": 4})
        self.assertTrue(first.ok)
        self.assertFalse(second.ok)
        # The registry turns executor exceptions into a structured error string;
        # it does not pass a failed executor's dict through as output.
        self.assertIn("rate limit", (second.error or "").lower())

    def test_invalid_action_arguments_never_reach_the_transport(self) -> None:
        registry = self.make_registry()
        bad_tap = registry.invoke("phone.tap", {"x": -1, "y": 2})
        bad_package = registry.invoke("phone.open_app", {"package": "com.evil;id"})
        self.assertFalse(bad_tap.ok)
        self.assertFalse(bad_package.ok)
        self.assertEqual(self.transport.calls, [])

    def test_text_is_forwarded_but_never_logged(self) -> None:
        secret = "myVeryPrivatePassword123"
        result = self.make_registry().invoke("phone.text", {"text": secret})
        self.assertTrue(result.ok)
        self.assertEqual(self.transport.calls[-1], ("text", (secret,)))
        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, log_text)
        self.assertNotIn("text=", log_text)

    # -- logging and events ----------------------------------------------

    def test_log_records_required_fields_without_raw_errors(self) -> None:
        failing = FakeTransport(fail=PhoneCommandError("secret backend detail", "timeout"))
        tools = PhoneTools(
            self.settings, transport=failing, bus=self.bus, log_path=self.log_path
        )
        registry = ToolRegistry(PermissionGate(auto_confirm=True), bus=self.bus)
        registry.register_provider(tools)
        result = registry.invoke("phone.open_app", {"package": "com.example.app"})
        self.assertFalse(result.ok)
        entries = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        for key in ("timestamp", "tool", "display_id", "target_package",
                    "duration_ms", "success", "error_category"):
            self.assertIn(key, entry)
        self.assertEqual(entry["tool"], "phone.open_app")
        self.assertEqual(entry["target_package"], "com.example.app")
        self.assertEqual(entry["error_category"], "timeout")
        self.assertFalse(entry["success"])
        self.assertNotIn("secret backend detail", self.log_path.read_text(encoding="utf-8"))

    def test_success_emits_phone_tool_events(self) -> None:
        events: list[object] = []
        self.bus.subscribe("phone.tool.*", events.append)
        self.make_registry().invoke("phone.devices")
        names = [event.name for event in events]  # type: ignore[union-attr]
        self.assertIn("phone.tool.started", names)
        self.assertIn("phone.tool.finished", names)

    def test_phone_text_is_masked_in_tool_started_events(self) -> None:
        bus = PhoneSafeEventBus()
        bus.emit("tool.started", tool="phone.text", arguments={"text": "private123"})
        bus.emit("tool.started", tool="other.type", arguments={"text": "public123"})
        phone_args = bus.history()[0].fields["arguments"]
        other_args = bus.history()[1].fields["arguments"]
        self.assertEqual(phone_args["text"], "***")
        self.assertEqual(other_args["text"], "public123")

    # -- lifecycle -------------------------------------------------------

    def test_close_closes_transport_once(self) -> None:
        self.tools.close()
        self.tools.close()
        self.assertTrue(self.transport.closed)


class PhoneConfigAndRuntimeTests(unittest.TestCase):
    def test_phone_settings_defaults_are_safe(self) -> None:
        phone = Settings().phone
        self.assertFalse(phone.enabled)
        self.assertEqual(phone.serial, "QCAENF75C65P8SPB")
        self.assertTrue(phone.virtual_display_required)
        self.assertTrue(phone.logging_enabled)
        self.assertGreater(phone.command_timeout, 0)
        self.assertGreater(phone.screenshot_timeout, 0)

    def test_phone_table_is_loaded_without_breaking_other_tables(self) -> None:
        settings = _apply_tables(Settings(), {
            "phone": {
                "enabled": True,
                "serial": "QCAENF75C65P8SPB",
                "adb_path": "C:\\adb.exe",
                "scrcpy_path": "C:\\scrcpy.exe",
                "command_timeout": 12.5,
                "screenshot_timeout": 22.5,
                "virtual_display_required": False,
                "logging_enabled": False,
            },
            "tools": {"execution": True},
        })
        self.assertTrue(settings.phone.enabled)
        self.assertEqual(settings.phone.adb_path, "C:\\adb.exe")
        self.assertEqual(settings.phone.command_timeout, 12.5)
        self.assertEqual(settings.phone.screenshot_timeout, 22.5)
        self.assertFalse(settings.phone.virtual_display_required)
        self.assertFalse(settings.phone.logging_enabled)
        self.assertTrue(settings.tools.execution)

    def test_runtime_registers_phone_tools_and_closes_transport(self) -> None:
        from alan.runtime import build_runtime

        settings = Settings()
        settings.phone.enabled = True
        fake = FakeTransport()
        with patch("alan.runtime.PhoneTransport", return_value=fake):
            runtime = build_runtime(settings, register_tools=True)
        names = {spec.name for spec in runtime.registry.specs()}
        self.assertTrue(EXPECTED_TOOLS <= names)
        self.assertIsNotNone(runtime.phone)
        self.assertEqual(len([n for n in names if n.startswith("phone.")]), len(EXPECTED_TOOLS))
        runtime.close()
        self.assertTrue(fake.closed)

    def test_runtime_starts_without_phone_when_disabled(self) -> None:
        from alan.runtime import build_runtime

        settings = Settings()
        settings.phone.enabled = False
        runtime = build_runtime(settings, register_tools=True)
        names = {spec.name for spec in runtime.registry.specs()}
        self.assertFalse(any(name.startswith("phone.") for name in names))
        self.assertIsNone(runtime.phone)
        runtime.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
