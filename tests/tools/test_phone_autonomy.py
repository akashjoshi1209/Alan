"""Mocked tests for bounded phone task execution.

The transport is faked. These tests verify Alan-side contracts only; they never
claim that a physical phone was driven.
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from alan.config import PhoneSettings, Settings, _apply_tables
from alan.core.events import EventBus, Events
from alan.interfaces.types import RiskLevel, new_id, utcnow
from alan.permissions.gate import PermissionGate, Policy
from alan.permissions.guards import Guard, GuardSet
from alan.permissions.rules import ActionRule, RuleSet
from alan.tools.phone import PhoneSafeEventBus, PhoneTools
from alan.tools.phone_autonomy import (
    AUTONOMOUS_ACTIONS,
    PhoneControl,
    PhoneTaskBlocked,
    PhoneTaskExecutor,
    PhoneTaskTools,
    _TaskContext,
)
from alan.tools.phone_transport import PhoneDisconnected
from alan.tools.registry import ToolRegistry

CANONICAL = {
    "EXECUTED_VERIFIED", "EXECUTED_UNVERIFIED", "FAILED", "BLOCKED",
    "PAUSED", "CANCELLED",
}
TASK_ARGS = {"goal": "open a safe app", "steps": []}


class FakeTransport:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.display = 9
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.counter = 0
        self.sensitive_title: str | None = None
        self.fail_action: Exception | None = None
        self.fail_devices: Exception | None = None
        self.on_action = None
        self.closed = False

    def _record(self, name: str, *args: object) -> dict[str, object]:
        self.calls.append((name, args))
        if self.on_action is not None:
            self.on_action()
        if self.fail_action is not None and name in {
            "tap", "swipe", "key", "open_app", "back",
        }:
            raise self.fail_action
        return {"ok": True, "display_id": self.display, "name": name}

    def devices(self) -> dict[str, object]:
        if self.fail_devices is not None:
            raise self.fail_devices
        return self._record("devices")

    def state(self, *, correlation_id: str | None = None) -> dict[str, object]:
        return {
            "ok": True,
            "serial": "QCAENF75C65P8SPB",
            "hidden_display": self.display,
            "display_id": self.display,
            "virtual_display_required": True,
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id or new_id("obs_"),
        }

    def ui_tree(self, *, correlation_id: str | None = None) -> dict[str, object]:
        title = self.sensitive_title or f"Window {self.counter}"
        return {
            "kind": "window_tree",
            "display_id": self.display,
            "windows": [{
                "title": title,
                "display_id": self.display,
                "attrs": "",
            }],
            "count": 1,
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id or new_id("obs_"),
        }

    def screenshot(
        self, path: str | None = None, *, correlation_id: str | None = None
    ) -> dict[str, object]:
        target = Path(path) if path else self.root / f"screen-{self.counter}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"fake-png-{self.counter}".encode("utf-8"))
        self.counter += 1
        return {
            "path": str(target),
            "display_id": self.display,
            "bytes": len(f"fake-png-{self.counter}".encode("utf-8")),
            "format": "png",
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id or new_id("obs_"),
            "width": 720,
            "height": 1280,
        }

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


class PhoneAutonomyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def harness(self, **overrides: object) -> SimpleNamespace:
        # Only PhoneSettings fields may reach the settings constructor. Test
        # doubles and injected collaborators are consumed explicitly first.
        autonomy_enabled = bool(overrides.pop("autonomy_enabled", True))
        bus = overrides.pop("bus", None) or PhoneSafeEventBus()
        gate = overrides.pop("gate", None) or PermissionGate(auto_confirm=True)
        control = overrides.pop("control", None) or PhoneControl()
        transport = overrides.pop("transport", None) or FakeTransport(self.root / "screens")
        fail_action = overrides.pop("fail_action", None)
        fail_devices = overrides.pop("fail_devices", None)
        sensitive_title = overrides.pop("sensitive_title", None)
        transport.fail_action = fail_action
        transport.fail_devices = fail_devices
        transport.sensitive_title = sensitive_title

        settings = PhoneSettings(
            enabled=True,
            adb_path=str(self.root / "adb.exe"),
            logging_enabled=True,
            autonomy_enabled=autonomy_enabled,
            **overrides,
        )
        Path(settings.adb_path).write_bytes(b"fake adb")
        phone_log = self.root / "phone-tools.log"
        autonomy_log = self.root / "phone-actions.jsonl"
        phone = PhoneTools(settings, transport=transport, bus=bus, log_path=phone_log)
        registry = ToolRegistry(gate, bus=bus)
        registry.register_provider(phone)
        executor = PhoneTaskExecutor(
            registry, bus, settings, control, log_path=autonomy_log
        )
        registry.register_provider(PhoneTaskTools(executor))
        return SimpleNamespace(
            settings=settings, bus=bus, gate=gate, transport=transport,
            phone=phone, registry=registry, control=control, executor=executor,
            phone_log=phone_log, autonomy_log=autonomy_log,
        )

    @staticmethod
    def steps(*tools: str) -> list[dict[str, object]]:
        args = {
            "phone.tap": {"x": 10, "y": 20},
            "phone.back": {},
            "phone.key": {"name": "BACK"},
            "phone.open_app": {"package": "com.example.safeapp"},
        }
        return [{"tool": name, "arguments": dict(args[name])} for name in tools]

    @staticmethod
    def output(result: object) -> dict[str, object]:
        payload = getattr(result, "output", None)
        assert isinstance(payload, dict), payload
        return payload

    def assert_canonical(self, result: dict[str, object]) -> None:
        status = str(result["status"])
        self.assertIn(status, CANONICAL)
        self.assertEqual(result["verification"], status)

    # -- execution and verification -------------------------------------

    def test_bounded_verified_execution_records_action_and_log(self) -> None:
        h = self.harness()
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "open a safe app",
            "steps": self.steps("phone.tap"),
            "session_id": "session-1",
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")
        self.assertEqual(result["action_count"], 1)
        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failure_count"], 0)
        self.assertEqual([call[0] for call in h.transport.calls[-1:]], ["tap"])
        self.assertTrue(result["task_id"])

        entries = [json.loads(line) for line in h.autonomy_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 1)
        for key in (
            "timestamp", "task_id", "session_id", "tool", "target_package",
            "display_id", "action_count", "risk_level", "duration_ms",
            "success", "verification_status", "pause_status", "kill_status",
            "recovery_attempt", "error_category",
        ):
            self.assertIn(key, entries[0])
        self.assertEqual(entries[0]["verification_status"], "EXECUTED_VERIFIED")
        self.assertEqual(entries[0]["task_id"], result["task_id"])
        self.assertEqual(entries[0]["display_id"], 9)

    def test_adb_zero_exit_is_not_proof_without_state_change(self) -> None:
        h = self.harness(require_action_verification=False)
        h.transport.screenshot = lambda path=None, *, correlation_id=None: {  # type: ignore[method-assign]
            "path": str(self.root / "fixed.png"),
            "display_id": h.transport.display,
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id,
            "width": 720,
            "height": 1280,
        }
        (self.root / "fixed.png").write_bytes(b"same bytes")
        h.transport.ui_tree = lambda *, correlation_id=None: {  # type: ignore[method-assign]
            "display_id": h.transport.display,
            "windows": [{"title": "same", "display_id": h.transport.display, "attrs": ""}],
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id,
        }
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "safe tap", "steps": self.steps("phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "EXECUTED_UNVERIFIED")
        self.assertEqual(result["reason"], "action_unverified")

    def test_unverified_action_fails_closed_when_verification_required(self) -> None:
        h = self.harness()
        h.transport.screenshot = lambda path=None, *, correlation_id=None: {  # type: ignore[method-assign]
            "path": str(self.root / "fixed-required.png"),
            "display_id": h.transport.display,
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id,
            "width": 720,
            "height": 1280,
        }
        (self.root / "fixed-required.png").write_bytes(b"same bytes")
        h.transport.ui_tree = lambda *, correlation_id=None: {  # type: ignore[method-assign]
            "display_id": h.transport.display,
            "windows": [{"title": "same", "display_id": h.transport.display, "attrs": ""}],
            "captured_at": utcnow().isoformat(),
            "correlation_id": correlation_id,
        }
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "safe tap", "steps": self.steps("phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["reason"], "action_unverified")

    # -- safety, control and resume --------------------------------------

    def test_pause_blocks_new_actions(self) -> None:
        h = self.harness()
        h.control.pause()
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "safe tap", "steps": self.steps("phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "PAUSED")
        self.assertEqual(result["reason"], "control_paused")
        self.assertFalse(any(call[0] == "tap" for call in h.transport.calls))

    def test_kill_cancels_active_task_and_requires_explicit_resume(self) -> None:
        h = self.harness()
        h.transport.on_action = h.control.kill
        first = self.output(h.registry.invoke("phone.task", {
            "goal": "two taps", "steps": self.steps("phone.tap", "phone.tap"),
        }))
        self.assert_canonical(first)
        self.assertEqual(first["status"], "CANCELLED")
        self.assertEqual(first["reason"], "control_killed")
        self.assertEqual(first["action_count"], 1)
        self.assertEqual(len([c for c in h.transport.calls if c[0] == "tap"]), 1)

        second = self.output(h.registry.invoke("phone.task", {
            "goal": "another tap", "steps": self.steps("phone.tap"),
        }))
        self.assertEqual(second["status"], "CANCELLED")
        self.assertEqual(second["reason"], "control_killed")
        self.assertEqual(len([c for c in h.transport.calls if c[0] == "tap"]), 1)

        h.transport.on_action = None
        h.control.resume()
        third = self.output(h.registry.invoke("phone.task", {
            "goal": "resumed tap", "steps": self.steps("phone.tap"),
        }))
        self.assertEqual(third["status"], "EXECUTED_VERIFIED")
        self.assertEqual(len([c for c in h.transport.calls if c[0] == "tap"]), 2)

    def test_pause_mid_task_stops_before_next_action(self) -> None:
        h = self.harness()
        h.transport.on_action = h.control.pause
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "two taps", "steps": self.steps("phone.tap", "phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "PAUSED")
        self.assertEqual(result["action_count"], 1)
        self.assertEqual(len([c for c in h.transport.calls if c[0] == "tap"]), 1)

    def test_sensitive_package_is_blocked_before_transport(self) -> None:
        h = self.harness()
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "open banking app",
            "steps": [{
                "tool": "phone.open_app",
                "arguments": {"package": "com.example.bank.app"},
            }],
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "sensitive_package")
        self.assertFalse(any(call[0] == "open_app" for call in h.transport.calls))

    def test_sensitive_ui_fails_closed_before_any_action(self) -> None:
        h = self.harness()
        h.transport.sensitive_title = "Payment confirmation"
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "safe tap", "steps": self.steps("phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "sensitive_ui")
        self.assertFalse(any(call[0] == "tap" for call in h.transport.calls))

    def test_text_home_and_non_back_keys_are_not_autonomous_actions(self) -> None:
        h = self.harness()
        blocked = (
            {"tool": "phone.text", "arguments": {"text": "hello"}},
            {"tool": "phone.home", "arguments": {}},
            {"tool": "phone.key", "arguments": {"name": "HOME"}},
        )
        for step in blocked:
            result = self.output(h.registry.invoke("phone.task", {
                "goal": "blocked action", "steps": [step],
            }))
            self.assert_canonical(result)
            self.assertEqual(result["status"], "BLOCKED")
        self.assertFalse(any(call[0] in {"text", "home"} for call in h.transport.calls))
        self.assertFalse(any(call[0] == "key" and call[1] == ("HOME",)
                             for call in h.transport.calls))

    def test_disabled_autonomy_and_nested_task_are_blocked(self) -> None:
        disabled = self.harness(autonomy_enabled=False)
        result = self.output(disabled.registry.invoke("phone.task", {
            "goal": "safe tap", "steps": self.steps("phone.tap"),
        }))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "autonomy_disabled")

        h = self.harness()
        h.executor._thread_local.active = True
        nested = h.executor.run("nested", self.steps("phone.tap"))
        self.assertEqual(nested["status"], "BLOCKED")
        self.assertEqual(nested["reason"], "nested_task")
        h.executor._thread_local.active = False

    # -- permission integration ------------------------------------------

    def test_rule_blocking_phone_act_prevents_task_execution(self) -> None:
        gate = PermissionGate(
            auto_confirm=True,
            rules=RuleSet([ActionRule("phone.act", "block", "operator block")]),
        )
        h = self.harness(gate=gate)
        result = h.registry.invoke("phone.task", {
            "goal": "safe tap", "steps": self.steps("phone.tap"),
        })
        self.assertFalse(result.ok)
        self.assertIn("permission denied", (result.error or "").lower())
        self.assertFalse(any(call[0] == "tap" for call in h.transport.calls))

    def test_guard_predicate_can_deny_a_nested_package_argument(self) -> None:
        def denies(args: dict) -> bool:
            return any(
                step.get("tool") == "phone.open_app"
                and step.get("arguments", {}).get("package") == "com.blocked.app"
                for step in args.get("steps", [])
            )

        gate = PermissionGate(auto_confirm=True)
        gate.set_guards(GuardSet([Guard(
            name="block-nested-package", capability="phone.act",
            reason="operator deny", predicate=denies,
        )]))
        h = self.harness(gate=gate)
        result = h.registry.invoke("phone.task", {
            "goal": "open app",
            "steps": [{
                "tool": "phone.open_app",
                "arguments": {"package": "com.blocked.app"},
            }],
        })
        self.assertFalse(result.ok)
        self.assertFalse(any(call[0] == "open_app" for call in h.transport.calls))

    def test_agent_ceiling_and_risk_level_are_unchanged(self) -> None:
        h = self.harness()
        spec = h.registry.spec("phone.task")
        assert spec is not None
        self.assertEqual(spec.risk, RiskLevel.MEDIUM_RISK)
        self.assertEqual(spec.permissions, ("phone.act",))
        self.assertEqual(spec.logging_policy, "redacted")
        self.assertLessEqual(set(AUTONOMOUS_ACTIONS), set(h.executor.tools.names()))

    # -- budgets, failures, loops and recovery ---------------------------

    def test_max_actions_per_task_counts_failed_actions(self) -> None:
        h = self.harness(max_actions_per_task=1)
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "two taps", "steps": self.steps("phone.tap", "phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "budget_exceeded")
        self.assertEqual(result["action_count"], 1)

    def test_failed_action_counts_toward_consecutive_failure_budget(self) -> None:
        h = self.harness(
            max_consecutive_failures=1,
            fail_action=PhoneDisconnected("adb lost"),
        )
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "failing tap", "steps": self.steps("phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["failure_count"], 1)
        self.assertEqual(result["action_count"], 1)
        entry = json.loads(h.autonomy_log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(entry["error_category"], "disconnected")
        self.assertFalse(entry["success"])

    def test_rate_limit_cannot_be_reset_by_starting_another_task(self) -> None:
        h = self.harness(max_actions_per_minute=1)
        first = self.output(h.registry.invoke("phone.task", {
            "goal": "first", "steps": self.steps("phone.tap"),
        }))
        self.assertEqual(first["status"], "EXECUTED_VERIFIED")
        second = self.output(h.registry.invoke("phone.task", {
            "goal": "second", "steps": self.steps("phone.tap"),
        }))
        self.assert_canonical(second)
        self.assertEqual(second["status"], "BLOCKED")
        self.assertEqual(second["reason"], "rate_limited")
        self.assertEqual(len([c for c in h.transport.calls if c[0] == "tap"]), 1)

    def test_duration_budget_uses_monotonic_time(self) -> None:
        h = self.harness()
        ctx = _TaskContext(task_id="t", session_id=None, goal="")
        ctx.started = time.monotonic() - 1000
        with self.assertRaises(PhoneTaskBlocked) as caught:
            h.executor._check_budgets(ctx)
        self.assertEqual(caught.exception.reason, "duration_exceeded")

    def test_identical_action_detection_uses_fixed_threshold(self) -> None:
        h = self.harness(max_repeated_actions=2)
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "repeat", "steps": self.steps("phone.tap", "phone.tap", "phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "repeated_action")
        self.assertEqual(result["action_count"], 2)

    def test_recovery_attempts_are_bounded(self) -> None:
        h = self.harness(max_recovery_attempts=1, fail_action=PhoneDisconnected("adb lost"))
        result = self.output(h.registry.invoke("phone.task", {
            "goal": "recover", "steps": self.steps("phone.tap", "phone.tap"),
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], "recovery_exhausted")
        self.assertEqual(result["recovery_attempts"], 1)
        self.assertIn("recovery_verified", result["diagnostics"])

    def test_transport_error_categories_are_fixed(self) -> None:
        self.assertEqual(PhoneTaskExecutor._category("PhoneUnauthorized: device is not authorized"), "unauthorized")
        self.assertEqual(PhoneTaskExecutor._category("PhoneDisconnected: adb lost"), "disconnected")
        self.assertEqual(PhoneTaskExecutor._category("PhoneDisplayNotFound: hidden display is not present"), "display_missing")
        self.assertEqual(PhoneTaskExecutor._category("PhoneCommandError: non-PNG image"), "screenshot_invalid")
        self.assertEqual(PhoneTaskExecutor._category("permission denied for phone.tap"), "permission_denied")
        self.assertEqual(PhoneTaskExecutor._category("secret exception text"), "tool_error")

    # -- logging, events and redaction -----------------------------------

    def test_goal_and_private_arguments_never_reach_logs_or_events(self) -> None:
        bus = PhoneSafeEventBus()
        h = self.harness(bus=bus)
        secret = "PRIVATE-PHRASE-123"
        result = self.output(h.registry.invoke("phone.task", {
            "goal": f"send {secret} to someone",
            "steps": self.steps("phone.tap"),
            "session_id": "private-session",
        }))
        self.assert_canonical(result)
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")
        log_text = h.autonomy_log.read_text(encoding="utf-8")
        self.assertNotIn(secret, log_text)
        # Session IDs are required audit fields; the private goal is not.
        self.assertIn("private-session", log_text)

        history = json.dumps([event.to_dict() for event in bus.history()], default=str)
        self.assertNotIn(secret, history)
        started = [e for e in bus.history()
                   if e.name == Events.TOOL_STARTED and e.fields.get("tool") == "phone.task"]
        self.assertTrue(started)
        self.assertEqual(started[0].fields["arguments"]["goal"], "***")
        self.assertEqual(started[0].fields["arguments"]["steps"], "***")

        bus.emit(Events.PERMISSION_REQUESTED, capability="phone.act",
                 arguments={"goal": secret, "text": secret})
        self.assertEqual(bus.history()[-1].fields["arguments"]["goal"], "***")

    # -- config and runtime wiring ---------------------------------------

    def test_phone_settings_overlay_is_clamped(self) -> None:
        settings = _apply_tables(Settings(), {"phone": {
            "autonomy_enabled": True,
            "global_pause": True,
            "max_actions_per_task": 999,
            "max_actions_per_minute": 0,
            "max_task_duration_seconds": 99999,
            "max_consecutive_failures": 99,
            "max_repeated_actions": 99,
            "max_recovery_attempts": -1,
            "observation_max_window_seconds": 99999,
            "require_action_verification": False,
        }})
        phone = settings.phone
        self.assertTrue(phone.autonomy_enabled)
        self.assertTrue(phone.global_pause)
        self.assertEqual(phone.max_actions_per_task, 200)
        self.assertEqual(phone.max_actions_per_minute, 1)
        self.assertEqual(phone.max_task_duration_seconds, 3600.0)
        self.assertEqual(phone.max_consecutive_failures, 20)
        self.assertEqual(phone.max_repeated_actions, 20)
        self.assertEqual(phone.max_recovery_attempts, 0)
        self.assertEqual(phone.observation_max_window_seconds, 300.0)
        self.assertFalse(phone.require_action_verification)

    def test_capability_mapping_is_explicit_only(self) -> None:
        from alan.core.orchestrator import _CAPABILITY_HANDLERS
        from alan.core.planner import HeuristicPlanner, _ACTION_TO_TOOL

        self.assertEqual(_ACTION_TO_TOOL.get("phone_task"), "phone.task")
        self.assertEqual(_CAPABILITY_HANDLERS.get("phone_task"), "phone.task")
        plan = HeuristicPlanner().plan("open a safe app on my phone and tap 1")
        self.assertNotIn("phone_task", plan.actions())

    def test_runtime_wires_control_status_and_close(self) -> None:
        from alan.runtime import build_runtime

        settings = Settings()
        settings.phone.enabled = True
        settings.phone.autonomy_enabled = True
        fake = FakeTransport(self.root / "runtime-screens")
        with patch("alan.runtime.PhoneTransport", return_value=fake):
            runtime = build_runtime(settings, register_tools=True)
        names = {spec.name for spec in runtime.registry.specs()}
        self.assertIn("phone.task", names)
        self.assertIsNotNone(runtime.phone_control)
        self.assertIsNotNone(runtime.phone_autonomy)
        status = runtime.status()["phone"]
        self.assertTrue(status["autonomy_enabled"])
        self.assertEqual(status["control"]["effective_state"], "running")
        self.assertTrue(runtime.phone_pause()["paused"])
        self.assertEqual(runtime.phone_resume()["effective_state"], "running")
        self.assertTrue(runtime.phone_kill()["killed"])
        self.assertFalse(runtime.phone_resume()["killed"])
        runtime.close()
        self.assertTrue(fake.closed)
        self.assertTrue(runtime.phone_control is not None and runtime.phone_control.status()["killed"])

    def test_phone_task_not_registered_when_autonomy_disabled(self) -> None:
        from alan.runtime import build_runtime

        settings = Settings()
        settings.phone.enabled = True
        settings.phone.autonomy_enabled = False
        fake = FakeTransport(self.root / "runtime-screens-off")
        with patch("alan.runtime.PhoneTransport", return_value=fake):
            runtime = build_runtime(settings, register_tools=True)
        names = {spec.name for spec in runtime.registry.specs()}
        self.assertNotIn("phone.task", names)
        self.assertEqual(runtime.phone_control.status()["active_tasks"], [])
        self.assertIsNotNone(runtime.phone_autonomy)
        runtime.close()

    # -- Phase 3B: correlated, fail-closed observations -------------------

    def install_observations(self, h, *, mutate=None) -> None:
        """Replace observation tools with coherent, optionally mutated payloads.

        ``mutate(which, payload, correlation_id)`` may alter exactly one payload
        after it is built, so a test can break one invariant while every other
        field stays valid. The minted correlation id is echoed by default.
        """
        shot_path = self.root / "obs-screen.png"
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        shot_path.write_bytes(b"deterministic-screenshot-bytes")

        def state(*, correlation_id=None):
            return {
                "ok": True,
                "serial": "QCAENF75C65P8SPB",
                "display_id": 9,
                "hidden_display": 9,
                "virtual_display_required": True,
                "captured_at": utcnow().isoformat(),
                "correlation_id": correlation_id,
            }

        def tree(*, correlation_id=None):
            return {
                "ok": True,
                "kind": "window_tree",
                "display_id": 9,
                "windows": [{"title": "Window", "display_id": 9, "attrs": ""}],
                "count": 1,
                "captured_at": utcnow().isoformat(),
                "correlation_id": correlation_id,
            }

        def screenshot(*, correlation_id=None):
            return {
                "ok": True,
                "path": str(shot_path),
                "display_id": 9,
                "bytes": len(b"deterministic-screenshot-bytes"),
                "format": "png",
                "width": 720,
                "height": 1280,
                "captured_at": utcnow().isoformat(),
                "correlation_id": correlation_id,
            }

        built = {"state": state, "tree": tree, "screenshot": screenshot}
        if mutate is not None:
            for key, fn in tuple(built.items()):
                def make(fn=fn, key=key):
                    def call(*, correlation_id=None):
                        payload = fn(correlation_id=correlation_id)
                        mutate(key, payload, correlation_id)
                        return payload
                    return call
                built[key] = make()
        h.transport.state = built["state"]
        h.transport.ui_tree = built["tree"]
        h.transport.screenshot = built["screenshot"]

    def run_safe_task(self, h) -> dict[str, object]:
        return self.output(h.registry.invoke("phone.task", {
            "goal": "safe tap",
            "steps": self.steps("phone.tap"),
        }))

    def assert_blocked(self, result: dict[str, object], reason: str) -> None:
        self.assert_canonical(result)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason"], reason)

    def test_valid_matching_observation_is_accepted(self) -> None:
        # The default FakeTransport emits coherent metadata and varies the
        # screenshot bytes per capture, so this exercises the real success path.
        h = self.harness(observation_max_window_seconds=10.0)
        result = self.run_safe_task(h)
        self.assert_canonical(result)
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")

        ctx = _TaskContext(task_id="obs", session_id=None, goal="")
        observation = h.executor._observe(ctx)
        self.assertEqual(observation.display_id, 9)
        self.assertEqual((observation.width, observation.height), (720, 1280))
        self.assertTrue(observation.correlation_id)
        self.assertIsNotNone(observation.captured_at)
        self.assertIsNotNone(observation.window_ms)

    def test_mismatched_display_ids_fail_closed(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "tree":
                payload["display_id"] = 10

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        result = self.run_safe_task(h)
        self.assert_blocked(result, "observation_mismatch")
        self.assertFalse(any(c[0] == "tap" for c in h.transport.calls))

    def test_physical_display_zero_is_rejected(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "screenshot":
                payload["display_id"] = 0

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_incomplete")

    def test_mismatched_correlation_ids_fail_closed(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "screenshot":
                payload["correlation_id"] = "replayed-from-previous-cycle"

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_mismatch")

    def test_missing_display_metadata_fail_closed(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "state":
                payload.pop("display_id", None)
                payload.pop("hidden_display", None)

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_incomplete")

    def test_missing_screenshot_dimensions_fail_closed(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "screenshot":
                payload.pop("height", None)

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_incomplete")

    def test_zero_screenshot_dimension_fail_closed(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "screenshot":
                payload["width"] = 0

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_incomplete")

    def test_missing_or_naive_timestamp_fail_closed(self) -> None:
        def mutate(which, payload, correlation_id):
            if which == "state":
                payload["captured_at"] = datetime.now().isoformat()  # tz-naive

        h = self.harness()
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_incomplete")

    def test_stale_observation_fail_closed(self) -> None:
        stale = (utcnow() - timedelta(seconds=300)).isoformat()

        def mutate(which, payload, correlation_id):
            payload["captured_at"] = stale

        h = self.harness(observation_max_window_seconds=10.0)
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_stale")

    def test_capture_exceeding_max_window_fail_closed(self) -> None:
        old = (utcnow() - timedelta(seconds=120)).isoformat()

        def mutate(which, payload, correlation_id):
            if which == "screenshot":
                payload["captured_at"] = old

        h = self.harness(observation_max_window_seconds=10.0)
        self.install_observations(h, mutate=mutate)
        self.assert_blocked(self.run_safe_task(h), "observation_stale")

    def test_dynamic_virtual_display_id_is_accepted(self) -> None:
        # A non-hardcoded virtual display id must flow through every observation
        # and be accepted without any physical-display fallback.
        h = self.harness()
        h.transport.display = 27
        ctx = _TaskContext(task_id="dyn", session_id=None, goal="")
        observation = h.executor._observe(ctx)
        self.assertEqual(observation.display_id, 27)
        result = self.run_safe_task(h)
        self.assert_canonical(result)
        self.assertEqual(result["status"], "EXECUTED_VERIFIED")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
