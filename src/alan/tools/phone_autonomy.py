"""Bounded, observable phone task execution.

This module is deliberately *not* a planner or a scheduler. The existing
orchestrator decides when a ``phone.task`` capability is appropriate; this
module takes an explicit, bounded list of steps and runs them through the
existing :class:`~alan.tools.registry.ToolRegistry` so the permission gate,
agent allow-lists and event bus remain the only execution path.

Every action is wrapped with a task context: monotonic budgets, loop detection,
fail-closed sensitive-UI checks, before/after observation fingerprints and a
fixed-vocabulary audit record. No raw exception text, typed text or UI content
is logged.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from ..config import HOME, PhoneSettings
from ..core.events import EventBus
from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec, new_id, utcnow
from .phone_display_collector import ValidatedCollectorPayload
from .phone_grounding import VALIDATED, GroundingResolver
from .registry import ScopedTools, ToolRegistry

#: The only actions an autonomous phone task may invoke. ``phone.text``,
#: ``phone.home`` and keys other than BACK stay unavailable until their
#: separate hardware validations pass. ``phone.locate`` is deferred.
AUTONOMOUS_ACTIONS = frozenset(
    {"phone.tap", "phone.swipe", "phone.open_app", "phone.back", "phone.key"}
)

#: Safe observations used to establish state before and after an action.
OBSERVATION_TOOLS = ("phone.state", "phone.ui_tree", "phone.screenshot")

#: Upper bound for reading a correlated screenshot into an ObservationBundle.
_MAX_OBSERVATION_SCREENSHOT_BYTES = 8 * 1024 * 1024

#: Fixed vocabulary only. These strings are safe to persist and to emit.
_VERIFICATION_VERIFIED = "EXECUTED_VERIFIED"
_VERIFICATION_UNVERIFIED = "EXECUTED_UNVERIFIED"
_VERIFICATION_FAILED = "FAILED"
_VERIFICATION_BLOCKED = "BLOCKED"
_VERIFICATION_PAUSED = "PAUSED"
_VERIFICATION_CANCELLED = "CANCELLED"

_ALLOWED_CATEGORIES = frozenset(
    {
        "adb_missing", "unauthorized", "disconnected", "timeout", "adb_error",
        "display_missing", "screenshot_invalid", "app_not_found",
        "invalid_argument", "rate_limited", "permission_denied",
        "confirmation_required", "phone_error", "tool_error",
        "sensitive_ui", "sensitive_package", "budget_exceeded",
        "duration_exceeded", "action_not_allowed", "sensitive_argument",
        "key_not_allowed", "observation_unavailable", "repeated_action",
        "recovery_exhausted", "nested_task", "autonomy_disabled",
        "control_paused", "control_killed", "duplicate_task_id",
        "invalid_argument", "consecutive_failures", "action_unverified",
        "action_failed", "completed_with_failures", "no_actions_executed",
        "interrupted",
        "observation_incomplete", "observation_mismatch", "observation_stale",
        # Phase 3D-D fixed bridge/validator categories. These are the only
        # strings allowed to reach an event or log from a collector failure.
        "serial_mismatch", "collector_unavailable", "collector_no_output",
        "collector_crash", "collector_queue_full", "credential_leakage",
        "invalid_protocol", "malformed_payload", "payload_too_large",
        "correlation_mismatch", "display_mismatch", "association_conflict",
        "association_unavailable", "unverified_association", "invalid_display",
        "invalid_timestamp", "stale_observation", "invalid_hierarchy",
        "hierarchy_too_large", "invalid_bounds", "out_of_bounds",
        "sensitive_screen", "unavailable_api", "missing_root",
        "window_disappeared", "collector_error", "missing_correlation_id",
    }
)

_SECRET_ARGUMENT_KEYS = frozenset(
    {"text", "message", "value", "password", "credential", "token", "secret",
     "api_key", "apikey", "authorization"}
)

# Package-level denial. Patterns are intentionally broad: a false positive
# stops a task, while a false negative could spend money or send a message.
_SENSITIVE_PACKAGE_PATTERNS = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        r"(?:^|\.)(?:bank|banking|upi|payment|payments|paytm|phonepe|googlepay|"
        r"paypal|wallet|transfer|finance|invest|trading|insurance)\b",
        r"^com\.android\.(?:settings|packageinstaller|provision|credential|"
        r"credentials|account|accounts)",
        r"^(?:com\.google\.android\.gms|com\.android\.vending)",
        r"(?:deviceadmin|device_admin|factoryreset|factory_reset|bootloader|"
        r"developeroptions|developer_options|permission)",
        r"(?:password|credential|account|login|auth)",
        r"(?:whatsapp|telegram|messenger|facebook|instagram|twitter|linkedin|"
        r"snapchat|discord|slack|gmail|outlook|sms|mms|contacts)",
    )
)

# UI-level denial. The task never logs the matched text, only the category.
_SENSITIVE_UI = re.compile(
    r"(?i)\b(?:bank|upi|payment|paytm|phonepe|google pay|paypal|transfer|"
    r"purchase|buy now|checkout|subscribe|subscription|account balance|"
    r"credit card|device admin|factory reset|bootloader|developer options|"
    r"delete account|password|credential|private message|messages?|send|"
    r"post|reply|comment|share|tweet|install|uninstall)\b"
)

_PACKAGE_IN_TEXT = re.compile(r"(?:package|component)[=:\s]+([A-Za-z][A-Za-z0-9_.]+)", re.I)

# The registry relays executor exceptions as ``Type: message`` strings, which
# strips the structured PhoneError category. Map only safe substrings back to
# the fixed vocabulary; never persist the message itself.
_CATEGORY_HINTS: tuple[tuple[str, str], ...] = (
    ("permission denied", "permission_denied"),
    ("confirmation required", "confirmation_required"),
    ("needs your approval", "confirmation_required"),
    ("rate limit", "rate_limited"),
    ("unauthor", "unauthorized"),
    ("disconnect", "disconnected"),
    ("timed out", "timeout"),
    ("timeout", "timeout"),
    ("multiple scrcpy virtual displays", "display_missing"),
    ("hidden display", "display_missing"),
    ("display is not present", "display_missing"),
    ("non-png", "screenshot_invalid"),
    ("no launchable activity", "app_not_found"),
    ("adb executable not found", "adb_missing"),
    ("invalid argument", "invalid_argument"),
    ("arguments are not allowed", "invalid_argument"),
    ("observation_incomplete", "observation_incomplete"),
    ("observation_mismatch", "observation_mismatch"),
    ("observation_stale", "observation_stale"),
    ("serial other than the pinned device", "serial_mismatch"),
    ("collector instrumentation failed", "collector_crash"),
    ("collector instrumentation is unavailable", "collector_unavailable"),
    ("collector payload queue is full", "collector_queue_full"),
    ("collector json payload is incomplete", "collector_no_output"),
    ("collector produced no json payload", "collector_no_output"),
    ("collector payload contains a credential field", "credential_leakage"),
    ("invalid protocol", "invalid_protocol"),
    ("malformed payload", "malformed_payload"),
    ("payload too large", "payload_too_large"),
    ("correlation mismatch", "correlation_mismatch"),
    ("display mismatch", "display_mismatch"),
    ("association conflict", "association_conflict"),
    ("stale observation", "stale_observation"),
    ("sensitive screen", "sensitive_screen"),
    ("adb", "adb_error"),
)


class PhoneTaskInterrupted(Exception):
    """Raised when the global control surface stops a running task."""

    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


class PhoneTaskBlocked(Exception):
    """Raised when a task must stop without being a transport failure."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PhoneTaskFailed(Exception):
    """Raised when a task must stop after a bounded failure."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PhoneControl:
    """Thread-safe global pause/kill state shared by every phone task."""

    def __init__(self, *, paused: bool = False) -> None:
        self._lock = threading.RLock()
        self._paused = bool(paused)
        self._killed = False
        self._active: set[str] = set()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "paused": self._paused,
                "killed": self._killed,
                "active_tasks": sorted(self._active),
                "effective_state": (
                    "killed" if self._killed else "paused" if self._paused else "running"
                ),
            }

    def pause(self) -> dict[str, Any]:
        with self._lock:
            self._paused = True
            return self.status()

    def kill(self) -> dict[str, Any]:
        with self._lock:
            self._killed = True
            return self.status()

    def resume(self) -> dict[str, Any]:
        with self._lock:
            self._paused = False
            self._killed = False
            return self.status()

    def begin(self, task_id: str) -> None:
        with self._lock:
            if self._killed:
                raise PhoneTaskInterrupted("control_killed")
            if self._paused:
                raise PhoneTaskInterrupted("control_paused")
            if task_id in self._active:
                raise PhoneTaskBlocked("duplicate_task_id")
            self._active.add(task_id)

    def end(self, task_id: str) -> None:
        with self._lock:
            self._active.discard(task_id)

    def check(self, *, observation: bool = False) -> None:
        """Check before an action (or observation) starts.

        Pause is deliberately narrower: it stops new actions while leaving
        observation calls able to record a safe stopping state. Kill blocks
        everything until an explicit resume.
        """
        with self._lock:
            if self._killed:
                raise PhoneTaskInterrupted("control_killed")
            if not observation and self._paused:
                raise PhoneTaskInterrupted("control_paused")


class PhoneActionLogger:
    """Append-only, fixed-vocabulary JSONL audit log for autonomous actions."""

    def __init__(self, path: Path, *, enabled: bool) -> None:
        self.path = Path(path)
        self.enabled = bool(enabled)
        self._lock = threading.RLock()

    def write(self, **fields: Any) -> None:
        if not self.enabled:
            return
        entry = {
            "timestamp": utcnow().isoformat(),
            "task_id": _safe_token(fields.get("task_id")),
            "session_id": _safe_token(fields.get("session_id")),
            "tool": _safe_token(fields.get("tool")),
            "target_package": _safe_token(fields.get("target_package")),
            "display_id": fields.get("display_id"),
            "action_count": fields.get("action_count"),
            "risk_level": _safe_token(fields.get("risk_level")),
            "duration_ms": round(float(fields.get("duration_ms") or 0.0), 2),
            "success": bool(fields.get("success")),
            "verification_status": _safe_token(fields.get("verification_status")),
            "pause_status": bool(fields.get("pause_status")),
            "kill_status": bool(fields.get("kill_status")),
            "recovery_attempt": int(fields.get("recovery_attempt") or 0),
            "error_category": _safe_token(fields.get("error_category")),
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            # Audit logging must never break or leak through the task result.
            return


@dataclass
class _Observation:
    display_id: int | None = None
    ui_hash: str | None = None
    screen_hash: str | None = None
    sensitive_category: str | None = None
    error_category: str | None = None
    # Correlation metadata: present only when one full cycle passed validation.
    correlation_id: str | None = None
    captured_at: str | None = None
    width: int | None = None
    height: int | None = None
    window_ms: float | None = None
    # Phase 3D-C: the authoritative collector payload and the shell evidence
    # used only for independent safety screening. Never set on the legacy path.
    collector_payload: ValidatedCollectorPayload | None = None
    ui_tree: dict[str, Any] | None = None
    screenshot_png: bytes = b""


def _parse_captured_at(value: Any) -> datetime | None:
    """Parse a timezone-aware UTC capture timestamp; otherwise fail closed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


@dataclass
class _TaskContext:
    task_id: str
    session_id: str | None
    goal: str
    started: float = field(default_factory=time.monotonic)
    action_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    recovery_attempts: int = 0
    action_signatures: list[str] = field(default_factory=list)
    loop_signatures: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    pause_status: bool = False
    kill_status: bool = False


class PhoneTaskExecutor:
    """Run a bounded phone step list through the ordinary tool registry."""

    def __init__(
        self,
        registry: ToolRegistry,
        bus: EventBus,
        settings: PhoneSettings,
        control: PhoneControl,
        *,
        log_path: Path | None = None,
        collector_transport: Any | None = None,
    ) -> None:
        self.registry = registry
        self.bus = bus
        self.settings = settings
        self.control = control
        # Optional to preserve the pre-3D-C executor contract. When supplied,
        # this is the same PhoneTransport instance used by PhoneTools, and a
        # validated collector observation is mandatory before any action.
        self._collector_transport = collector_transport
        self._grounding = GroundingResolver()
        self.logger = PhoneActionLogger(
            log_path or HOME / "logs" / "phone-actions.jsonl",
            enabled=settings.logging_enabled,
        )
        self.tools = ScopedTools(
            registry,
            allowed=frozenset(
                set(OBSERVATION_TOOLS) | {"phone.devices"} | AUTONOMOUS_ACTIONS
            ),
            ceiling=RiskLevel.MEDIUM_RISK,
        )
        self._thread_local = threading.local()
        self._task_lock = threading.RLock()
        self._tasks: dict[str, _TaskContext] = {}
        # Rate limiting is executor-wide, not per task. Otherwise a caller could
        # reset the budget by finishing one task and starting another.
        self._rate_lock = threading.Lock()
        self._rate_times: deque[float] = deque()

    # -- public API -------------------------------------------------------

    def run(
        self,
        goal: str,
        steps: Sequence[dict[str, Any]],
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.settings.autonomy_enabled:
            return self._immediate("autonomy_disabled", "autonomy_disabled", session_id)
        if bool(getattr(self._thread_local, "active", False)):
            return self._immediate("nested_task", "nested_task", session_id)
        if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 500:
            return self._immediate("invalid_argument", "invalid_argument", session_id)
        if not isinstance(steps, (list, tuple)) or not steps:
            return self._immediate("invalid_argument", "invalid_argument", session_id)

        task_id = new_id("phone_task_")
        ctx = _TaskContext(task_id=task_id, session_id=session_id, goal=goal.strip())
        with self._task_lock:
            self._tasks[task_id] = ctx
        self._thread_local.active = True
        self._emit("phone.task.started", ctx, goal_length=len(goal.strip()), steps=len(steps))

        status = _VERIFICATION_FAILED
        reason = "not_started"
        try:
            self.control.begin(task_id)
            observation = self._observe(ctx)
            self._assert_sensitive_ui(observation)
            self._assert_observable(observation)
            status = _VERIFICATION_VERIFIED
            reason = "completed"

            for step in steps:
                try:
                    self.control.check()
                    self._check_budgets(ctx)
                    name, arguments = self._validate_step(step)
                    self._assert_sensitive_ui(observation)
                    self._assert_safe_arguments(name, arguments)
                    self._ground_step(observation, name, arguments)

                    before = observation
                    self.control.check()
                    started = time.monotonic()
                    result = self.tools.invoke(
                        name,
                        arguments,
                        agent="phone-autonomy",
                        session_id=session_id,
                        trace_id=task_id,
                    )
                    duration_ms = (time.monotonic() - started) * 1000
                    ctx.action_count += 1
                    ok = bool(result.ok)

                    if ok:
                        ctx.success_count += 1
                        ctx.consecutive_failures = 0
                    else:
                        ctx.failure_count += 1
                        ctx.consecutive_failures += 1

                    interrupted: PhoneTaskInterrupted | None = None
                    try:
                        observation = self._observe(ctx)
                    except PhoneTaskInterrupted as exc:
                        interrupted = exc
                    changed = self._verified_change(before, observation)
                    if not ok:
                        verification = _VERIFICATION_FAILED
                    elif changed:
                        verification = _VERIFICATION_VERIFIED
                    else:
                        verification = _VERIFICATION_UNVERIFIED

                    category = None if ok else self._category(result.error)
                    display_id = self._display_id(result.output, observation)
                    target_package = self._target_package(name, arguments, result.output)
                    state = self.control.status()
                    record = {
                        "tool": name,
                        "success": ok,
                        "verification_status": verification,
                        "error_category": category,
                        "display_id": display_id,
                        "target_package": target_package,
                    }
                    ctx.actions.append(record)
                    self.logger.write(
                        task_id=task_id,
                        session_id=session_id,
                        tool=name,
                        target_package=target_package,
                        display_id=display_id,
                        action_count=ctx.action_count,
                        risk_level="medium_risk",
                        duration_ms=duration_ms,
                        success=ok,
                        verification_status=verification,
                        pause_status=state["paused"],
                        kill_status=state["killed"],
                        recovery_attempt=ctx.recovery_attempts,
                        error_category=category,
                    )
                    self._emit(
                        "phone.task.action", ctx, tool=name, success=ok,
                        verification=verification, error_category=category,
                        display_id=display_id, target_package=target_package,
                        action_count=ctx.action_count,
                    )

                    if interrupted is not None:
                        raise interrupted
                    self._record_loop(ctx, name, arguments, observation, result, category)
                    if not ok:
                        if ctx.consecutive_failures >= self.settings.max_consecutive_failures:
                            raise PhoneTaskFailed("consecutive_failures")
                        if category in self._recoverable() and self._recover(ctx):
                            continue
                        raise PhoneTaskFailed(category or "action_failed")
                    if not changed and self.settings.require_action_verification:
                        raise PhoneTaskFailed("action_unverified")
                except PhoneTaskInterrupted as exc:
                    ctx.pause_status = self.control.status()["paused"]
                    ctx.kill_status = self.control.status()["killed"]
                    status = (
                        _VERIFICATION_CANCELLED if exc.state == "control_killed"
                        else _VERIFICATION_PAUSED
                    )
                    reason = exc.state
                    break
                except PhoneTaskBlocked as exc:
                    status, reason = _VERIFICATION_BLOCKED, exc.reason
                    break
                except PhoneTaskFailed as exc:
                    status, reason = _VERIFICATION_FAILED, exc.reason
                    ctx.diagnostics.append(exc.reason)
                    break
                except Exception as exc:  # noqa: BLE001 - fixed category only
                    status = _VERIFICATION_FAILED
                    reason = self._category(getattr(exc, "category", None) or "tool_error")
                    ctx.diagnostics.append(reason)
                    break

            if status == _VERIFICATION_VERIFIED and ctx.failure_count:
                status, reason = _VERIFICATION_UNVERIFIED, "completed_with_failures"
            elif status == _VERIFICATION_VERIFIED and ctx.success_count == 0:
                status, reason = _VERIFICATION_UNVERIFIED, "no_actions_executed"
            elif status == _VERIFICATION_VERIFIED and any(
                action["verification_status"] == _VERIFICATION_UNVERIFIED
                for action in ctx.actions
            ):
                status, reason = _VERIFICATION_UNVERIFIED, "action_unverified"
        except PhoneTaskInterrupted as exc:
            ctx.pause_status = self.control.status()["paused"]
            ctx.kill_status = self.control.status()["killed"]
            status = (
                _VERIFICATION_CANCELLED if exc.state == "control_killed"
                else _VERIFICATION_PAUSED
            )
            reason = exc.state
        except PhoneTaskBlocked as exc:
            status, reason = _VERIFICATION_BLOCKED, exc.reason
        except PhoneTaskFailed as exc:
            status, reason = _VERIFICATION_FAILED, exc.reason
            ctx.diagnostics.append(exc.reason)
        except Exception as exc:  # noqa: BLE001 - fixed category only
            status = _VERIFICATION_FAILED
            reason = self._category(getattr(exc, "category", None) or "tool_error")
            ctx.diagnostics.append(reason)
        finally:
            self.control.end(task_id)
            with self._task_lock:
                self._tasks.pop(task_id, None)
            self._thread_local.active = False
            final = self._result(ctx, status, reason)
            self._emit("phone.task.finished", ctx, status=final["status"], reason=final["reason"])
        return final

    # -- internals --------------------------------------------------------

    def _immediate(
        self, _status: str, reason: str, session_id: str | None
    ) -> dict[str, Any]:
        ctx = _TaskContext(task_id="", session_id=session_id, goal="")
        ctx.diagnostics.append(reason)
        return self._result(ctx, _VERIFICATION_BLOCKED, reason)

    def _result(self, ctx: _TaskContext, status: str, reason: str) -> dict[str, Any]:
        control = self.control.status()
        return {
            "ok": status == _VERIFICATION_VERIFIED,
            "status": status,
            "reason": reason,
            "task_id": ctx.task_id,
            "session_id": ctx.session_id,
            "action_count": ctx.action_count,
            "success_count": ctx.success_count,
            "failure_count": ctx.failure_count,
            "recovery_attempts": ctx.recovery_attempts,
            "verification": status,
            "pause_status": bool(ctx.pause_status or control["paused"]),
            "kill_status": bool(ctx.kill_status or control["killed"]),
            "diagnostics": list(dict.fromkeys(ctx.diagnostics)),
            "actions": [dict(action) for action in ctx.actions],
            "duration_ms": round((time.monotonic() - ctx.started) * 1000, 2),
        }

    def _emit(self, name: str, ctx: _TaskContext, **fields: Any) -> None:
        payload: dict[str, Any] = {
            "task_id": ctx.task_id,
            "session_id": ctx.session_id,
            "action_count": ctx.action_count,
        }
        # Action events carry their own action_count; without the update the
        # common field and the event field collide and abort the task.
        payload.update(fields)
        self.bus.emit(name, **payload)

    def _invoke(self, name: str, arguments: dict[str, Any], ctx: _TaskContext) -> Any:
        self.control.check(observation=True)
        return self.tools.invoke(
            name, arguments, agent="phone-autonomy",
            session_id=ctx.session_id, trace_id=ctx.task_id,
        )

    def _observe(self, ctx: _TaskContext) -> _Observation:
        """Capture one correlated observation before any action is allowed.

        Without a collector transport this keeps the original shell-observation
        contract. When a collector transport is supplied, a validated collector
        payload is taken first and becomes the authoritative correlation id,
        display id, dimensions and hierarchy; shell tools are still captured,
        but only for independent sensitive-window screening and change hashes.
        No payload means no observation: there is no shell hierarchy fallback.
        """
        collector: ValidatedCollectorPayload | None = None
        if self._collector_transport is not None:
            collector = self._collector_transport.take_collector_payload()
            if collector is None and getattr(self.settings, "collector_bridge_enabled", False):
                # One bounded bridge invocation fills an empty observation
                # cycle. The flag is off by default, and this changes only how
                # an observation is obtained -- never the allowed action set.
                try:
                    bridge_status = self._collector_transport.capture_collector_snapshot()
                except Exception as exc:  # noqa: BLE001 - fixed category only
                    reason = self._category(getattr(exc, "category", None) or "tool_error")
                    raise PhoneTaskBlocked(reason) from exc
                if not isinstance(bridge_status, dict) or bridge_status.get("ok") is not True:
                    raise PhoneTaskBlocked("collector_unavailable")
                collector = self._collector_transport.take_collector_payload()
            if collector is None or not collector.actionable:
                raise PhoneTaskBlocked("observation_unavailable")
            if (
                not isinstance(collector.correlation_id, str)
                or not collector.correlation_id.startswith("obs_")
                or isinstance(collector.display_id, bool)
                or not isinstance(collector.display_id, int)
                or collector.display_id <= 0
            ):
                raise PhoneTaskBlocked("observation_unavailable")
            correlation_id = collector.correlation_id
        else:
            correlation_id = new_id("obs_")

        cycle_started = time.monotonic()
        try:
            state = self._invoke("phone.state", {"correlation_id": correlation_id}, ctx)
            tree = self._invoke("phone.ui_tree", {"correlation_id": correlation_id}, ctx)
            shot = self._invoke("phone.screenshot", {"correlation_id": correlation_id}, ctx)
        except PhoneTaskInterrupted:
            raise
        except Exception as exc:  # noqa: BLE001 - fixed category only
            raise PhoneTaskBlocked(
                self._category(getattr(exc, "category", None) or "tool_error")
            ) from exc

        # Every capture must have succeeded. Map transport/tool errors to their
        # fixed category rather than masking them as an observation error.
        for result in (state, tree, shot):
            if not result.ok:
                raise PhoneTaskBlocked(self._category(result.error))
            if not isinstance(result.output, dict):
                raise PhoneTaskBlocked("observation_incomplete")
        state_out: dict[str, Any] = state.output  # type: ignore[assignment]
        tree_out: dict[str, Any] = tree.output  # type: ignore[assignment]
        shot_out: dict[str, Any] = shot.output  # type: ignore[assignment]

        max_window = self.settings.observation_max_window_seconds

        def display_of(payload: dict[str, Any], *, state_fallback: bool = False) -> int | None:
            raw = payload.get("display_id")
            if state_fallback and raw is None:
                raw = payload.get("hidden_display")
            if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                return None
            return raw

        # 1. Display id: present, positive (never physical display 0), and equal
        # across all observations. With a collector, its display is authoritative.
        state_display = display_of(state_out, state_fallback=True)
        tree_display = display_of(tree_out)
        shot_display = display_of(shot_out)
        if state_display is None or tree_display is None or shot_display is None:
            raise PhoneTaskBlocked("observation_incomplete")
        if not (state_display == tree_display == shot_display):
            raise PhoneTaskBlocked("observation_mismatch")
        if collector is not None and state_display != collector.display_id:
            raise PhoneTaskBlocked("observation_mismatch")

        # 2. Correlation id: every observation must echo the cycle id, which is
        # the validated collector correlation when one is present.
        for payload in (state_out, tree_out, shot_out):
            if payload.get("correlation_id") != correlation_id:
                raise PhoneTaskBlocked("observation_mismatch")

        # 3. Timestamps: timezone-aware UTC, inside a bounded window and not
        # stale. A queued collector payload must still be fresh at action time.
        stamps: list[datetime] = []
        for payload in (state_out, tree_out, shot_out):
            parsed = _parse_captured_at(payload.get("captured_at"))
            if parsed is None:
                raise PhoneTaskBlocked("observation_incomplete")
            stamps.append(parsed)
        oldest, newest = min(stamps), max(stamps)
        if (newest - oldest).total_seconds() > max_window:
            raise PhoneTaskBlocked("observation_stale")
        if (utcnow() - oldest).total_seconds() > max_window:
            raise PhoneTaskBlocked("observation_stale")
        elapsed = time.monotonic() - cycle_started
        if elapsed > max_window:
            raise PhoneTaskBlocked("observation_stale")
        if collector is not None:
            collector_at = _parse_captured_at(collector.captured_at)
            if collector_at is None:
                raise PhoneTaskBlocked("observation_incomplete")
            if (utcnow() - collector_at).total_seconds() > max_window:
                raise PhoneTaskBlocked("observation_stale")
            if any(abs((collector_at - stamp).total_seconds()) > max_window for stamp in stamps):
                raise PhoneTaskBlocked("observation_stale")

        # 4. Screenshot dimensions: parsed from the real capture by the
        # transport, never guessed or defaulted, and equal to collector metrics.
        width, height = shot_out.get("width"), shot_out.get("height")
        if (
            isinstance(width, bool) or not isinstance(width, int) or width <= 0
            or isinstance(height, bool) or not isinstance(height, int) or height <= 0
        ):
            raise PhoneTaskBlocked("observation_incomplete")
        if collector is not None and (width, height) != (collector.width, collector.height):
            raise PhoneTaskBlocked("observation_mismatch")

        screenshot_png = b""
        if collector is not None:
            shot_path = shot_out.get("path")
            if not isinstance(shot_path, str) or not shot_path:
                raise PhoneTaskBlocked("observation_incomplete")
            try:
                size = Path(shot_path).stat().st_size
                if size <= 0 or size > _MAX_OBSERVATION_SCREENSHOT_BYTES:
                    raise PhoneTaskBlocked("observation_incomplete")
                screenshot_png = Path(shot_path).read_bytes()
            except OSError as exc:
                raise PhoneTaskBlocked("observation_incomplete") from exc
            if not screenshot_png:
                raise PhoneTaskBlocked("observation_incomplete")

        observation = _Observation(
            display_id=state_display,
            ui_hash=_hash_value(tree_out.get("windows")),
            screen_hash=_hash_file(shot_out.get("path")),
            sensitive_category=self._sensitive_ui(tree_out),
            correlation_id=correlation_id,
            captured_at=newest.isoformat(),
            width=width,
            height=height,
            window_ms=round(elapsed * 1000, 2),
            collector_payload=collector,
            ui_tree=tree_out if collector is not None else None,
            screenshot_png=screenshot_png,
        )
        if not observation.ui_hash or not observation.screen_hash:
            raise PhoneTaskBlocked("observation_incomplete")
        return observation

    def _assert_sensitive_ui(self, observation: _Observation) -> None:
        if observation.sensitive_category:
            raise PhoneTaskBlocked("sensitive_ui")

    @staticmethod
    def _assert_observable(observation: _Observation) -> None:
        """Fail closed when state cannot be established before acting."""
        if observation.error_category or not observation.ui_hash or not observation.screen_hash:
            raise PhoneTaskBlocked("observation_unavailable")

    @staticmethod
    def _point_in_bounds(point: tuple[int, int], bounds: tuple[int, int, int, int]) -> bool:
        x, y = point
        left, top, right, bottom = bounds
        return left <= x < right and top <= y < bottom

    @staticmethod
    def _element_bounds(element: Any) -> tuple[int, int, int, int] | None:
        if not isinstance(element, dict):
            return None
        raw = element.get("bounds")
        if not isinstance(raw, dict):
            return None
        try:
            bounds = (
                raw["left"], raw["top"], raw["right"], raw["bottom"]
            )
        except KeyError:
            return None
        if any(isinstance(value, bool) or not isinstance(value, int) for value in bounds):
            return None
        left, top, right, bottom = bounds
        if left < 0 or top < 0 or right <= left or bottom <= top:
            return None
        return bounds

    @classmethod
    def _coordinate_target(
        cls, hierarchy: dict[str, Any], point: tuple[int, int]
    ) -> str | None:
        """Derive a grounding target from the element containing a coordinate.

        The resolver remains the authority on association, uniqueness and
        geometry. This only supplies the identity text it matches against; it
        never returns coordinates or overrides a failed association.
        """
        elements = hierarchy.get("elements")
        if not isinstance(elements, list):
            return None
        containing = [
            element for element in elements
            if cls._point_in_bounds(point, cls._element_bounds(element) or (0, 0, 0, 0))
        ]
        if not containing:
            return None
        first = containing[0]
        for key in ("text", "content_description", "resource_id"):
            value = first.get(key) if isinstance(first, dict) else None
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _coordinates(name: str, arguments: dict[str, Any]) -> list[tuple[int, int]]:
        def integer(key: str) -> int | None:
            value = arguments.get(key)
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            return value

        if name == "phone.tap":
            x, y = integer("x"), integer("y")
            return [(x, y)] if x is not None and y is not None else []
        if name == "phone.swipe":
            x1, y1 = integer("x1"), integer("y1")
            x2, y2 = integer("x2"), integer("y2")
            if None in (x1, y1, x2, y2):
                return []
            return [(x1, y1), (x2, y2)]  # type: ignore[list-item]
        return []

    def _ground_step(
        self, observation: _Observation, name: str, arguments: dict[str, Any]
    ) -> None:
        """Require a VALIDATED collector candidate before coordinate actions."""
        if self._collector_transport is None or observation.collector_payload is None:
            return
        collector = observation.collector_payload
        if not collector.actionable:
            raise PhoneTaskBlocked("observation_unavailable")
        coordinates = self._coordinates(name, arguments)
        if not coordinates:
            if name in {"phone.tap", "phone.swipe"}:
                raise PhoneTaskBlocked("invalid_argument")
            # Non-coordinate actions still require the validated observation
            # above, but have no element geometry to ground.
            return
        if observation.width is None or observation.height is None:
            raise PhoneTaskBlocked("observation_unavailable")
        for x, y in coordinates:
            if not (0 <= x < observation.width and 0 <= y < observation.height):
                raise PhoneTaskBlocked("invalid_argument")
        target = self._coordinate_target(collector.hierarchy, coordinates[0])
        if not target:
            raise PhoneTaskBlocked("observation_unavailable")
        bundle = collector.to_observation_bundle(
            screenshot_png=observation.screenshot_png,
            ui_tree=observation.ui_tree or {},
        )
        result = self._grounding.resolve(target, bundle)
        if result.status != VALIDATED or result.bounds is None:
            raise PhoneTaskBlocked("observation_unavailable")
        if not all(self._point_in_bounds(point, result.bounds) for point in coordinates):
            raise PhoneTaskBlocked("observation_unavailable")

    def _check_budgets(self, ctx: _TaskContext) -> None:
        if ctx.action_count >= self.settings.max_actions_per_task:
            raise PhoneTaskBlocked("budget_exceeded")
        if (time.monotonic() - ctx.started) >= self.settings.max_task_duration_seconds:
            raise PhoneTaskBlocked("duration_exceeded")
        if ctx.recovery_attempts >= self.settings.max_recovery_attempts:
            raise PhoneTaskBlocked("recovery_exhausted")
        self._check_rate_limit(ctx)

    def _check_rate_limit(self, ctx: _TaskContext) -> None:  # noqa: ARG002
        now = time.monotonic()
        with self._rate_lock:
            while self._rate_times and now - self._rate_times[0] > 60.0:
                self._rate_times.popleft()
            if len(self._rate_times) >= self.settings.max_actions_per_minute:
                raise PhoneTaskBlocked("rate_limited")
            self._rate_times.append(now)

    @staticmethod
    def _validate_step(step: Any) -> tuple[str, dict[str, Any]]:
        if not isinstance(step, dict):
            raise PhoneTaskBlocked("invalid_argument")
        name = step.get("tool")
        arguments = step.get("arguments", {})
        if name not in AUTONOMOUS_ACTIONS or not isinstance(arguments, dict):
            raise PhoneTaskBlocked("action_not_allowed")
        return name, dict(arguments)

    @staticmethod
    def _assert_safe_arguments(name: str, arguments: dict[str, Any]) -> None:
        if _contains_secret_argument(arguments):
            raise PhoneTaskBlocked("sensitive_argument")
        if name == "phone.key" and str(arguments.get("name", "")).upper() != "BACK":
            raise PhoneTaskBlocked("key_not_allowed")
        if name == "phone.open_app":
            package = str(arguments.get("package", ""))
            if sensitive_package(package):
                raise PhoneTaskBlocked("sensitive_package")

    @staticmethod
    def _verified_change(before: _Observation, after: _Observation) -> bool:
        """A transition counts only when both before and after were captured."""
        if not (before.ui_hash and before.screen_hash and after.ui_hash and after.screen_hash):
            return False
        return before.ui_hash != after.ui_hash or before.screen_hash != after.screen_hash

    def _record_loop(
        self,
        ctx: _TaskContext,
        name: str,
        arguments: dict[str, Any],
        observation: _Observation,
        result: Any,
        category: str | None,
    ) -> None:
        action_payload = {
            "tool": name,
            "arguments": _safe_arguments(arguments),
            "ok": bool(getattr(result, "ok", False)),
            "error": category,
            "output": _output_shape(getattr(result, "output", None)),
        }
        action_signature = _hash_value(action_payload) or ""
        ctx.action_signatures.append(action_signature)
        # Count the action itself as well as the observed transition. A tap that
        # changes the clock but not the app is still the same repeated action.
        if ctx.action_signatures.count(action_signature) >= self.settings.max_repeated_actions:
            raise PhoneTaskBlocked("repeated_action")

        state_signature = _hash_value(
            {
                **action_payload,
                "display_id": observation.display_id,
                "ui": observation.ui_hash,
                "screen": observation.screen_hash,
            }
        ) or ""
        ctx.loop_signatures.append(state_signature)
        if ctx.loop_signatures.count(state_signature) >= self.settings.max_repeated_actions:
            raise PhoneTaskBlocked("repeated_action")

    @staticmethod
    def _recoverable() -> frozenset[str]:
        return frozenset(
            {"disconnected", "display_missing", "timeout", "adb_error", "phone_error"}
        )

    def _recover(self, ctx: _TaskContext) -> bool:
        """Bounded stop/check/rediscover/verify sequence. No restarts."""
        if ctx.recovery_attempts >= self.settings.max_recovery_attempts:
            raise PhoneTaskBlocked("recovery_exhausted")
        ctx.recovery_attempts += 1
        ctx.diagnostics.append("recovery_device_check")
        devices = self._invoke("phone.devices", {}, ctx)
        if not devices.ok:
            ctx.diagnostics.append("recovery_device_failed")
            return False
        ctx.diagnostics.append("recovery_gate_check")
        state = self._invoke("phone.state", {}, ctx)
        if not state.ok or not isinstance(state.output, dict):
            ctx.diagnostics.append("recovery_gate_failed")
            return False
        display = state.output.get("hidden_display")
        if not isinstance(display, int) or display <= 0:
            ctx.diagnostics.append("recovery_display_missing")
            return False
        observation = self._observe(ctx)
        self._assert_sensitive_ui(observation)
        if observation.display_id != display:
            ctx.diagnostics.append("recovery_verify_failed")
            return False
        ctx.diagnostics.append("recovery_verified")
        self.control.check()
        return True

    @staticmethod
    def _category(value: Any) -> str:
        token = str(value or "tool_error").strip().lower()
        if token in _ALLOWED_CATEGORIES:
            return token
        # Structured categories are lost when the registry relays an exception
        # as text. Classify only a small, fixed set of safe substrings.
        for needle, category in _CATEGORY_HINTS:
            if needle in token:
                return category
        return "tool_error"

    @staticmethod
    def _display_id(output: Any, observation: _Observation) -> int | None:
        if isinstance(output, dict):
            display = output.get("display_id")
            if isinstance(display, int) and display > 0:
                return display
        return observation.display_id

    @staticmethod
    def _target_package(name: str, arguments: dict[str, Any], output: Any) -> str | None:
        if name == "phone.open_app":
            return _safe_token(arguments.get("package"))
        if isinstance(output, dict):
            return _safe_token(output.get("package"))
        return None

    def _sensitive_ui(self, tree: dict[str, Any]) -> str | None:
        windows = tree.get("windows") or ()
        if not isinstance(windows, (list, tuple)):
            return None
        for window in windows:
            if not isinstance(window, dict):
                continue
            text = " ".join(
                str(window.get(key, "")) for key in ("title", "attrs")
            )
            for match in _PACKAGE_IN_TEXT.finditer(text):
                if sensitive_package(match.group(1)):
                    return "sensitive_package"
            if _SENSITIVE_UI.search(text):
                return "sensitive_ui"
        return None


def sensitive_package(package: str) -> str | None:
    """Return a fixed category when a package is outside autonomous scope."""
    token = str(package or "")
    for pattern in _SENSITIVE_PACKAGE_PATTERNS:
        if pattern.search(token):
            return "sensitive_package"
    return None


def _safe_token(value: Any) -> str | None:
    if value is None:
        return None
    token = str(value)
    if not token or len(token) > 120 or not re.fullmatch(r"[A-Za-z0-9_.:/\-]+", token):
        return "redacted"
    return token


def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        str(key): "***" if str(key).lower() in _SECRET_ARGUMENT_KEYS else value
        for key, value in sorted(arguments.items(), key=lambda item: str(item[0]))
    }


def _contains_secret_argument(value: Any) -> bool:
    """Refuse sensitive payloads even when nested inside a step argument."""
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).lower() in _SECRET_ARGUMENT_KEYS or _contains_secret_argument(nested):
                return True
        return False
    if isinstance(value, (list, tuple, set)):
        return any(_contains_secret_argument(item) for item in value)
    return False


def _output_shape(value: Any) -> Any:
    """A shape-only, non-sensitive projection of a tool output for fingerprints."""
    if isinstance(value, dict):
        return {
            str(key): _output_shape(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return {"list": len(value)}
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return None


def _hash_value(value: Any) -> str | None:
    try:
        raw = json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    except Exception:  # noqa: BLE001 - a fingerprint is best-effort
        return None
    return hashlib.sha256(raw).hexdigest()


def _hash_file(path: Any) -> str | None:
    if not path:
        return None
    try:
        return hashlib.sha256(Path(str(path)).read_bytes()).hexdigest()
    except OSError:
        return None


class PhoneTaskTools(ToolProvider):
    """Expose the bounded executor as one ordinary, gated Alan tool."""

    name = "phone_autonomy"

    def __init__(self, executor: PhoneTaskExecutor) -> None:
        self.executor = executor

    def available(self) -> tuple[bool, str]:
        if not self.executor.settings.autonomy_enabled:
            return False, "phone autonomy is disabled"
        control = self.executor.control.status()
        if control["killed"]:
            return False, "phone control is killed; explicit resume required"
        if control["paused"]:
            return False, "phone control is paused"
        return True, "bounded phone task executor ready"

    def tools(self) -> Sequence[ToolSpec]:
        step_schema = {
            "type": "object",
            "properties": {
                "tool": {
                    "type": "string",
                    "enum": sorted(AUTONOMOUS_ACTIONS),
                },
                "arguments": {
                    "type": "object",
                    "additionalProperties": True,
                },
            },
            "required": ["tool", "arguments"],
            "additionalProperties": False,
        }
        return [
            ToolSpec(
                name="phone.task",
                description=(
                    "Run a bounded, verified sequence of allowed phone actions. "
                    "Text entry, Home and sensitive packages/UI are refused."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "goal": {"type": "string", "minLength": 1, "maxLength": 500},
                        "steps": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": self.executor.settings.max_actions_per_task,
                            "items": step_schema,
                        },
                        "session_id": {"type": "string", "maxLength": 120},
                    },
                    "required": ["goal", "steps"],
                    "additionalProperties": False,
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "status": {"type": "string"},
                        "task_id": {"type": "string"},
                        "action_count": {"type": "integer"},
                    },
                },
                risk=RiskLevel.MEDIUM_RISK,
                permissions=("phone.act",),
                timeout=max(
                    60.0,
                    float(self.executor.settings.max_task_duration_seconds) + 30.0,
                ),
                logging_policy="redacted",
                executor=lambda goal, steps, session_id=None: self.executor.run(
                    goal, steps, session_id=session_id
                ),
                tags=("phone", "autonomy"),
            )
        ]


__all__ = [
    "AUTONOMOUS_ACTIONS",
    "PhoneActionLogger",
    "PhoneControl",
    "PhoneTaskExecutor",
    "PhoneTaskTools",
    "sensitive_package",
]
