"""Phone tools: observation and bounded interaction on the hidden display.

The transport owns ADB. This module owns the Alan-facing contract: tool specs,
risk levels, approvals through the existing permission gate, a small action rate
limit, structured phone logging, and event-bus reporting. It never starts the
gate script, never accepts a serial from a tool argument, and never falls back
to the phone's physical display.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Sequence

from ..config import HOME, PhoneSettings
from ..core.events import EventBus, Events
from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec, redact, utcnow
from .phone_transport import (
    PhoneDisplay,
    PhoneError,
    PhoneTransport,
    validate_key,
    validate_package,
    validate_text,
)

OBSERVE_PERMISSION = "phone.observe"
ACT_PERMISSION = "phone.act"

_FORBIDDEN_ARGUMENTS = frozenset(
    {"serial", "adb_serial", "adb_path", "scrcpy_path", "display_id", "display"}
)


def default_phone_log_path() -> Path:
    """The operator-facing phone log, beside the gate script's own log."""
    return HOME / "logs" / "phone-tools.log"


class PhoneSafeEventBus(EventBus):
    """Event bus that masks raw typed text in phone tool-start events.

    ``ToolRegistry.invoke`` emits redacted arguments before an executor runs.
    Alan's generic redactor does not treat a key named ``text`` as a secret, but
    phone text can be a password or a private message. This narrow override
    masks only phone tool arguments, so no other tool's trace changes.
    """

    def emit(self, name: str, **fields: Any) -> Any:
        tool = str(fields.get("tool", ""))
        capability = str(fields.get("capability", ""))
        phone_scope = tool.startswith("phone.") or capability.startswith("phone.")

        if name == Events.TOOL_STARTED and phone_scope:
            args = fields.get("arguments")
            if isinstance(args, dict):
                safe_args = self._mask_arguments(args, tool=tool)
                fields["arguments"] = safe_args
        elif name == Events.PERMISSION_REQUESTED and phone_scope:
            # The gate emits request arguments on this event too. Without the
            # same mask, a phone.text value or a phone.task goal would bypass
            # the tool.started protection and reach the JSONL trace.
            args = fields.get("arguments")
            if isinstance(args, dict):
                fields["arguments"] = self._mask_arguments(args, tool=tool)
        return super().emit(name, **fields)

    @staticmethod
    def _mask_arguments(args: dict[str, Any], *, tool: str) -> dict[str, Any]:
        safe_args = dict(args)
        for key in ("text", "message", "value", "goal"):
            if key in safe_args:
                safe_args[key] = "***"
        # A phone.task argument carries a goal and an opaque step list. Neither
        # belongs in a trace: the goal can restate a private message, and the
        # steps are already recorded as fixed-vocabulary per-action events.
        # The registry emits permission.requested for phone.task with
        # capability="phone.act" and no tool field, so recognise the task
        # payload by shape as well as by tool name.
        if tool == "phone.task" or ("goal" in safe_args and "steps" in safe_args):
            for key in ("goal", "steps", "session_id"):
                if key in safe_args:
                    safe_args[key] = "***"
        return safe_args


class PhoneTools(ToolProvider):
    """Expose the authorized phone as ordinary, gated Alan tools."""

    name = "phone"

    def __init__(
        self,
        settings: PhoneSettings,
        *,
        transport: PhoneTransport | Any = None,
        bus: EventBus | None = None,
        log_path: Path | None = None,
    ) -> None:
        self.settings = settings
        self.bus = bus or EventBus()
        self.log_path = Path(log_path) if log_path is not None else default_phone_log_path()
        self.transport = transport or PhoneTransport(
            adb_path=settings.adb_path,
            serial=settings.serial,
            scrcpy_path=settings.scrcpy_path,
            command_timeout=settings.command_timeout,
            screenshot_timeout=settings.screenshot_timeout,
            collector_timeout=settings.collector_timeout,
            virtual_display_required=settings.virtual_display_required,
        )
        self._specs = self._build_specs()
        self._action_times: deque[float] = deque()
        self._rate_lock = threading.RLock()
        self._log_lock = threading.RLock()
        # The Phase 1 limiter was hard-coded to 30; it is now an operator
        # budget. Both manual and autonomous phone actions share this ceiling.
        self._max_actions_per_minute = max(1, int(settings.max_actions_per_minute))
        self._closed = False
        if self.settings.logging_enabled:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    # -- tool metadata ---------------------------------------------------

    @staticmethod
    def _object(properties: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        }

    def _build_specs(self) -> list[ToolSpec]:
        command_timeout = min(30.0, max(1.0, float(self.settings.command_timeout)))
        screenshot_timeout = min(30.0, max(1.0, float(self.settings.screenshot_timeout)))
        handlers: dict[str, tuple[Callable[..., Any], bool, float]] = {
            "phone.devices": (self._devices, False, command_timeout),
            "phone.state": (self._state, False, command_timeout),
            "phone.screenshot": (self._screenshot, False, screenshot_timeout),
            "phone.ui_tree": (self._ui_tree, False, command_timeout),
            "phone.tap": (self._tap, True, command_timeout),
            "phone.swipe": (self._swipe, True, command_timeout),
            "phone.text": (self._text, True, command_timeout),
            "phone.key": (self._key, True, command_timeout),
            "phone.open_app": (self._open_app, True, command_timeout),
            "phone.home": (self._home, True, command_timeout),
            "phone.back": (self._back, True, command_timeout),
        }
        descriptions = {
            "phone.devices": "List the pinned, authorized phone only.",
            "phone.state": "Report phone authorization and the hidden display ID.",
            "phone.screenshot": "Capture the hidden virtual display, never the physical screen.",
            "phone.ui_tree": "Read windows belonging to the hidden virtual display.",
            "phone.tap": "Tap coordinates on the hidden display.",
            "phone.swipe": "Swipe coordinates on the hidden display.",
            "phone.text": "Type text into the hidden display (value is never logged).",
            "phone.key": "Press an allowlisted Android key on the hidden display.",
            "phone.open_app": "Launch a validated package on the hidden display.",
            "phone.home": "Press Home on the hidden display.",
            "phone.back": "Press Back on the hidden display.",
        }
        schemas: dict[str, dict[str, Any]] = {
            "phone.tap": self._object({
                "x": {"type": "integer", "minimum": 0, "maximum": 10000},
                "y": {"type": "integer", "minimum": 0, "maximum": 10000},
            }, ("x", "y")),
            "phone.swipe": self._object({
                "x1": {"type": "integer", "minimum": 0, "maximum": 10000},
                "y1": {"type": "integer", "minimum": 0, "maximum": 10000},
                "x2": {"type": "integer", "minimum": 0, "maximum": 10000},
                "y2": {"type": "integer", "minimum": 0, "maximum": 10000},
                "duration_ms": {"type": "integer", "minimum": 0, "maximum": 10000},
            }, ("x1", "y1", "x2", "y2")),
            "phone.text": self._object({
                "text": {"type": "string", "minLength": 1, "maxLength": 200},
            }, ("text",)),
            "phone.key": self._object({
                "name": {"type": "string", "description": "Allowlisted key alias, e.g. BACK."},
            }, ("name",)),
            "phone.open_app": self._object({
                "package": {"type": "string", "pattern": r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$"},
            }, ("package",)),
        }
        # Observation tools accept an optional correlation id so one caller can
        # tie state, UI tree and screenshot into a single observation cycle. It
        # is additive: existing callers that pass no arguments are unchanged.
        correlation_arg = {"type": "string", "minLength": 1, "maxLength": 120}
        for observation_name in ("phone.state", "phone.ui_tree", "phone.screenshot"):
            schemas[observation_name] = self._object({"correlation_id": correlation_arg})
        output_schema = self._object({
            "ok": {"type": "boolean"},
            "display_id": {"type": "integer"},
            "path": {"type": "string"},
            "package": {"type": "string"},
            "captured_at": {"type": "string"},
            "correlation_id": {"type": "string"},
            "width": {"type": "integer"},
            "height": {"type": "integer"},
        })

        specs: list[ToolSpec] = []
        for name, (handler, is_action, timeout) in handlers.items():
            specs.append(ToolSpec(
                name=name,
                description=descriptions[name],
                input_schema=schemas.get(name, self._object({})),
                output_schema=output_schema,
                risk=RiskLevel.MEDIUM_RISK if is_action else RiskLevel.SAFE,
                permissions=(ACT_PERMISSION,) if is_action else (OBSERVE_PERMISSION,),
                timeout=timeout,
                logging_policy="redacted",
                executor=self._executor(name, handler, is_action),
                tags=("phone", "action" if is_action else "observe"),
            ))
        return specs

    def tools(self) -> Sequence[ToolSpec]:
        return list(self._specs)

    def available(self) -> tuple[bool, str]:
        if not self.settings.enabled:
            return False, "phone tools are disabled"
        if not Path(self.settings.adb_path).is_file():
            return False, f"adb executable not found: {self.settings.adb_path}"
        checker = getattr(self.transport, "available", None)
        if callable(checker):
            try:
                return bool(checker()[0]), str(checker()[1])
            except Exception as exc:  # noqa: BLE001 - availability must not raise
                return False, f"phone availability check failed: {redact(str(exc))}"
        return True, "pinned phone transport configured"

    # -- execution wrapper ------------------------------------------------

    def _executor(
        self, name: str, handler: Callable[..., Any], is_action: bool
    ) -> Callable[..., Any]:
        def run(**kwargs: Any) -> Any:
            started = time.perf_counter()
            display_id: int | None = None
            target_package: str | None = None
            category: str | None = None
            succeeded = False

            self.bus.emit(
                "phone.tool.started", tool=name,
                display_id=display_id, target_package=target_package,
            )
            try:
                self._reject_control_arguments(kwargs)
                if is_action:
                    self._check_rate_limit()
                if name == "phone.open_app":
                    target_package = validate_package(kwargs.get("package"))
                result = handler(**kwargs)
                if isinstance(result, dict):
                    raw_display = result.get("display_id")
                    if isinstance(raw_display, int):
                        display_id = raw_display
                succeeded = True
                return result
            except PhoneError as exc:
                category = exc.category
                display_id = exc.display_id if exc.display_id is not None else display_id
                raise
            except Exception as exc:  # noqa: BLE001 - registry expects exceptions
                category = getattr(exc, "category", "tool_error") or "tool_error"
                raise
            finally:
                duration = (time.perf_counter() - started) * 1000
                self._write_log(
                    tool=name,
                    display_id=display_id,
                    target_package=target_package,
                    duration_ms=duration,
                    success=succeeded,
                    error_category=category,
                )
                self.bus.emit(
                    "phone.tool.finished" if succeeded else "phone.tool.failed",
                    tool=name, duration_ms=duration, display_id=display_id,
                    target_package=target_package, error_category=category,
                )

        return run

    @staticmethod
    def _reject_control_arguments(args: dict[str, Any]) -> None:
        found = sorted(set(args) & _FORBIDDEN_ARGUMENTS)
        if found:
            raise PhoneError(
                f"arguments are not allowed for phone tools: {', '.join(found)}",
                "invalid_argument",
            )

    def _check_rate_limit(self) -> None:
        now = time.monotonic()
        with self._rate_lock:
            while self._action_times and now - self._action_times[0] > 60.0:
                self._action_times.popleft()
            if len(self._action_times) >= self._max_actions_per_minute:
                raise PhoneError(
                    "phone action rate limit reached; wait a moment",
                    "rate_limited",
                )
            self._action_times.append(now)

    def _write_log(
        self,
        *,
        tool: str,
        display_id: int | None,
        target_package: str | None,
        duration_ms: float,
        success: bool,
        error_category: str | None,
    ) -> None:
        if not self.settings.logging_enabled:
            return
        entry = {
            "timestamp": utcnow().isoformat(),
            "tool": redact(tool),
            "display_id": display_id,
            "target_package": redact(target_package) if target_package else None,
            "duration_ms": round(duration_ms, 2),
            "success": success,
            # Categories are from a fixed vocabulary. Raw exception text is
            # deliberately absent: it can contain typed passwords or messages.
            "error_category": redact(error_category) if error_category else None,
        }
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_lock, self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
        except OSError:
            pass

    # -- handlers ---------------------------------------------------------

    @staticmethod
    def _bounded_int(value: Any, name: str, *, high: int = 10000) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
            raise PhoneError(f"{name} must be an integer between 0 and {high}", "invalid_argument")
        return value

    def _devices(self) -> Any:
        return self.transport.devices()

    def _state(self, *, correlation_id: str | None = None) -> Any:
        return self.transport.state(correlation_id=correlation_id)

    def _screenshot(self, *, correlation_id: str | None = None) -> Any:
        return self.transport.screenshot(correlation_id=correlation_id)

    def _ui_tree(self, *, correlation_id: str | None = None) -> Any:
        return self.transport.ui_tree(correlation_id=correlation_id)

    def _tap(self, *, x: Any, y: Any) -> Any:
        return self.transport.tap(
            self._bounded_int(x, "x"), self._bounded_int(y, "y")
        )

    def _swipe(
        self, *, x1: Any, y1: Any, x2: Any, y2: Any, duration_ms: Any = 300
    ) -> Any:
        return self.transport.swipe(
            self._bounded_int(x1, "x1"),
            self._bounded_int(y1, "y1"),
            self._bounded_int(x2, "x2"),
            self._bounded_int(y2, "y2"),
            self._bounded_int(duration_ms, "duration_ms", high=10000),
        )

    def _text(self, *, text: Any) -> Any:
        validate_text(text)
        return self.transport.text(text)

    def _key(self, *, name: Any) -> Any:
        validate_key(name)
        return self.transport.key(name)

    def _open_app(self, *, package: Any) -> Any:
        validate_package(package)
        return self.transport.open_app(package)

    def _home(self) -> Any:
        return self.transport.home()

    def _back(self) -> Any:
        return self.transport.back()

    # -- lifecycle --------------------------------------------------------

    def close(self) -> None:
        with self._rate_lock:
            if self._closed:
                return
            self._closed = True
        self.transport.close()


__all__ = [
    "PhoneDisplay",
    "PhoneSafeEventBus",
    "PhoneTools",
    "default_phone_log_path",
]
