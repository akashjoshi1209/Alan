"""Phase 3D-B — narrow validation boundary for display-scoped collector payloads.

This module validates JSON emitted by an approved Android accessibility
collector and maps it onto the *existing* phone grounding contract. It does not
start ADB, install an APK, change a device setting, capture a screenshot, call a
model, or create a second transport/grounding engine.

Fail-closed policy
------------------

* Only association_status ``VERIFIED`` can produce actionable hierarchy bounds.
* ``UNVERIFIED``, ``CONFLICT`` and ``UNAVAILABLE`` observations are diagnostic
  only; their element bounds are removed before the payload reaches grounding.
* Protocol, correlation, freshness, display identity, display metrics source,
  hierarchy size/shape, bounds and sensitive-screen checks all fail closed.
* Errors and result categories are fixed vocabulary. Raw accessibility text is
  never included in an exception or a log line.

The conversion in :func:`to_observation_bundle` is the only bridge into
:mod:`alan.tools.phone_grounding`. It emits the existing verified token and
matching ``associated_display_id`` only when the collector proved association.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

# Must stay in sync with DisplayAccessibilityCollector.PROTOCOL_VERSION.
PROTOCOL_VERSION = 1

VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"
CONFLICT = "CONFLICT"
UNAVAILABLE = "UNAVAILABLE"

ASSOCIATION_STATUSES = frozenset({VERIFIED, UNVERIFIED, CONFLICT, UNAVAILABLE})
DISPLAY_METRICS_SOURCE = "DisplayManager"

MAX_PAYLOAD_BYTES = 2_000_000
MAX_OBSERVATIONS = 64
MAX_ELEMENTS = 500
MAX_DEPTH = 20
MAX_TEXT_CHARS = 120
MAX_FIELD_CHARS = 200
MAX_STATUS_CHARS = 80
MAX_CORRELATION_CHARS = 120
MAX_DISPLAY_DIMENSION = 10_000

# Fixed rejection vocabulary.
INVALID_PROTOCOL = "invalid_protocol"
MALFORMED_PAYLOAD = "malformed_payload"
PAYLOAD_TOO_LARGE = "payload_too_large"
MISSING_CORRELATION = "missing_correlation_id"
CORRELATION_MISMATCH = "correlation_mismatch"
INVALID_DISPLAY = "invalid_display"
DISPLAY_MISMATCH = "display_mismatch"
ASSOCIATION_CONFLICT = "association_conflict"
ASSOCIATION_UNAVAILABLE = "association_unavailable"
UNVERIFIED_ASSOCIATION = "unverified_association"
INVALID_TIMESTAMP = "invalid_timestamp"
STALE_OBSERVATION = "stale_observation"
INVALID_HIERARCHY = "invalid_hierarchy"
HIERARCHY_TOO_LARGE = "hierarchy_too_large"
INVALID_BOUNDS = "invalid_bounds"
OUT_OF_BOUNDS = "out_of_bounds"
SENSITIVE_SCREEN = "sensitive_screen"
UNAVAILABLE_API = "unavailable_api"
MISSING_ROOT = "missing_root"
WINDOW_DISAPPEARED = "window_disappeared"
COLLECTOR_ERROR = "collector_error"

_REJECTION_CATEGORIES = frozenset(
    {
        INVALID_PROTOCOL, MALFORMED_PAYLOAD, PAYLOAD_TOO_LARGE,
        MISSING_CORRELATION, CORRELATION_MISMATCH, INVALID_DISPLAY,
        DISPLAY_MISMATCH, ASSOCIATION_CONFLICT, ASSOCIATION_UNAVAILABLE,
        UNVERIFIED_ASSOCIATION, INVALID_TIMESTAMP, STALE_OBSERVATION,
        INVALID_HIERARCHY, HIERARCHY_TOO_LARGE, INVALID_BOUNDS, OUT_OF_BOUNDS,
        SENSITIVE_SCREEN, UNAVAILABLE_API, MISSING_ROOT, WINDOW_DISAPPEARED,
        COLLECTOR_ERROR,
    }
)

# Collector-side conditions that must never yield actionable coordinates.
_BLOCKING_COLLECTOR_STATUS = {
    "UNSUPPORTED_API": (ASSOCIATION_UNAVAILABLE, UNAVAILABLE_API),
    "UI_AUTOMATION_UNAVAILABLE": (ASSOCIATION_UNAVAILABLE, COLLECTOR_ERROR),
    "UI_AUTOMATION_FLAGS_UNAVAILABLE": (ASSOCIATION_UNAVAILABLE, COLLECTOR_ERROR),
    "WINDOWS_UNAVAILABLE": (ASSOCIATION_UNAVAILABLE, COLLECTOR_ERROR),
    "NO_TARGET_WINDOWS": (ASSOCIATION_UNAVAILABLE, ASSOCIATION_UNAVAILABLE),
    "DISPLAY_UNAVAILABLE": (ASSOCIATION_UNAVAILABLE, COLLECTOR_ERROR),
    "DISPLAY_CONFLICT": (ASSOCIATION_CONFLICT, ASSOCIATION_CONFLICT),
    "INVALID_DISPLAY_ID": (ASSOCIATION_CONFLICT, INVALID_DISPLAY),
    "INVALID_WINDOW_ID": (UNVERIFIED, COLLECTOR_ERROR),
    "INVALID_WINDOW_BOUNDS": (UNVERIFIED, INVALID_BOUNDS),
    "MISSING_ROOT": (UNVERIFIED, MISSING_ROOT),
    "WINDOW_DISAPPEARED": (UNVERIFIED, WINDOW_DISAPPEARED),
    "BLOCKED_SENSITIVE_SCREEN": (UNVERIFIED, SENSITIVE_SCREEN),
    "LIMIT_EXCEEDED": (UNVERIFIED, HIERARCHY_TOO_LARGE),
    "INCOMPLETE": (UNVERIFIED, COLLECTOR_ERROR),
    "ERROR": (UNAVAILABLE, COLLECTOR_ERROR),
    "INVALID_ARGUMENT": (UNAVAILABLE, COLLECTOR_ERROR),
}

_SENSITIVE_UI = re.compile(
    r"(?i)\b(?:bank|banking|upi|pay|payment|payments|paytm|phonepe|"
    r"google pay|paypal|wallet|transfer|finance|invest|trading|"
    r"purchase|buy now|checkout|subscribe|subscription|account balance|"
    r"credit card|card|cvv|otp|device admin|factory reset|bootloader|"
    r"developer options|delete account|password|credential|private message|"
    r"messages?|chat|whatsapp|telegram|send|post|reply|comment|share|"
    r"tweet|install|uninstall|permission|login|auth|account)\b"
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f]")


class DisplayCollectorError(Exception):
    """Fail-closed rejection carrying only a fixed category."""

    def __init__(self, category: str) -> None:
        self.category = category if category in _REJECTION_CATEGORIES else MALFORMED_PAYLOAD
        super().__init__(self.category)


@dataclass(frozen=True)
class DisplayObservation:
    """One validated window observation from the Android collector."""

    protocol_version: int
    correlation_id: str
    captured_at: str
    display_id: int
    window_id: int
    window_type: int
    window_bounds: dict[str, int] | None
    hierarchy: dict[str, Any]
    association_status: str
    collector_status: str
    width: int
    height: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "correlation_id": self.correlation_id,
            "captured_at": self.captured_at,
            "display_id": self.display_id,
            "window_id": self.window_id,
            "window_type": self.window_type,
            "window_bounds": dict(self.window_bounds) if self.window_bounds else None,
            "hierarchy": self.hierarchy,
            "association_status": self.association_status,
            "collector_status": self.collector_status,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class ValidatedCollectorPayload:
    """Validated payload plus the resolver-compatible hierarchy it produced."""

    correlation_id: str
    display_id: int
    captured_at: str
    width: int
    height: int
    hierarchy: dict[str, Any]
    observations: tuple[DisplayObservation, ...]
    diagnostic_windows: tuple[dict[str, Any], ...]
    association_status: str
    collector_status: str
    rejection_category: str | None
    actionable: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "correlation_id": self.correlation_id,
            "display_id": self.display_id,
            "captured_at": self.captured_at,
            "width": self.width,
            "height": self.height,
            "hierarchy": self.hierarchy,
            "observations": [item.to_dict() for item in self.observations],
            "windows_seen": [dict(item) for item in self.diagnostic_windows],
            "association_status": self.association_status,
            "collector_status": self.collector_status,
            "rejection_category": self.rejection_category,
            "actionable": self.actionable,
        }

    def to_observation_bundle(
        self,
        *,
        screenshot_png: bytes = b"",
        ui_tree: dict[str, Any] | None = None,
    ) -> Any:
        """Build the existing ``ObservationBundle`` without changing grounding."""
        from .phone_grounding import ObservationBundle

        return ObservationBundle(
            correlation_id=self.correlation_id,
            display_id=self.display_id,
            captured_at=self.captured_at,
            width=self.width,
            height=self.height,
            hierarchy=self.hierarchy,
            screenshot_png=screenshot_png,
            ui_tree=dict(ui_tree) if isinstance(ui_tree, dict) else {},
        )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _clean_text(value: Any, limit: int = MAX_TEXT_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    return _CONTROL_CHARS.sub(" ", value)[:limit]


def _parse_aware(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _flag(value: Any) -> bool:
    return value is True


def _bounds_dict(value: Any, width: int, height: int) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise DisplayCollectorError(INVALID_BOUNDS)
    try:
        bounds = {
            "left": value["left"],
            "top": value["top"],
            "right": value["right"],
            "bottom": value["bottom"],
        }
    except KeyError as exc:
        raise DisplayCollectorError(INVALID_BOUNDS) from exc
    if not all(_is_int(part) for part in bounds.values()):
        raise DisplayCollectorError(INVALID_BOUNDS)
    left, top, right, bottom = (
        bounds["left"], bounds["top"], bounds["right"], bounds["bottom"]
    )
    if left < 0 or top < 0 or right <= left or bottom <= top:
        raise DisplayCollectorError(INVALID_BOUNDS)
    if right > width or bottom > height:
        raise DisplayCollectorError(OUT_OF_BOUNDS)
    return bounds


def _node_elements(
    node: Any,
    state: dict[str, Any],
    *,
    width: int,
    height: int,
    depth: int = 0,
) -> None:
    if depth > MAX_DEPTH:
        raise DisplayCollectorError(HIERARCHY_TOO_LARGE)
    if not isinstance(node, dict):
        raise DisplayCollectorError(INVALID_HIERARCHY)
    if state["count"] >= MAX_ELEMENTS:
        state["truncated"] = True
        raise DisplayCollectorError(HIERARCHY_TOO_LARGE)
    state["count"] += 1

    element_id = node.get("id", node.get("element_id"))
    if not isinstance(element_id, str) or not element_id:
        raise DisplayCollectorError(INVALID_HIERARCHY)
    if len(element_id) > MAX_FIELD_CHARS:
        raise DisplayCollectorError(HIERARCHY_TOO_LARGE)

    password = node.get("password") is True
    text = "" if password else _clean_text(node.get("text"))
    description = "" if password else _clean_text(node.get("content_description"))
    resource_id = _clean_text(node.get("resource_id"), MAX_FIELD_CHARS)
    class_name = _clean_text(node.get("class_name"), MAX_FIELD_CHARS)

    if password:
        state["sensitive"] = True
    evidence = " ".join((text, description, resource_id, class_name))
    if _SENSITIVE_UI.search(evidence):
        state["sensitive"] = True

    state["elements"].append(
        {
            "element_id": element_id,
            "text": text,
            "content_description": description,
            "resource_id": resource_id,
            "class_name": class_name,
            "bounds": _bounds_dict(node.get("bounds"), width, height),
            "clickable": _flag(node.get("clickable")),
            "enabled": _flag(node.get("enabled")),
            "focused": _flag(node.get("focused")),
            "scrollable": _flag(node.get("scrollable")),
            "password": password,
        }
    )

    children = node.get("children", [])
    if children is None:
        children = []
    if not isinstance(children, list):
        raise DisplayCollectorError(INVALID_HIERARCHY)
    for child in children:
        _node_elements(child, state, width=width, height=height, depth=depth + 1)


def _flatten_hierarchy(
    hierarchy: Any, *, width: int, height: int
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Return (elements, sensitive, root_missing) from a bounded hierarchy."""
    if not isinstance(hierarchy, dict):
        raise DisplayCollectorError(INVALID_HIERARCHY)
    if hierarchy.get("truncated") is True:
        raise DisplayCollectorError(HIERARCHY_TOO_LARGE)
    declared_count = hierarchy.get("node_count", 0)
    if _is_int(declared_count) and declared_count > MAX_ELEMENTS:
        raise DisplayCollectorError(HIERARCHY_TOO_LARGE)

    state: dict[str, Any] = {"count": 0, "truncated": False, "sensitive": False, "elements": []}
    root_missing = False
    if "root" in hierarchy:
        root = hierarchy.get("root")
        if root is None:
            root_missing = True
        else:
            _node_elements(root, state, width=width, height=height)
    elif isinstance(hierarchy.get("elements"), list):
        for node in hierarchy["elements"]:
            _node_elements(node, state, width=width, height=height)
    else:
        raise DisplayCollectorError(INVALID_HIERARCHY)

    if state["truncated"] or len(state["elements"]) > MAX_ELEMENTS:
        raise DisplayCollectorError(HIERARCHY_TOO_LARGE)
    return state["elements"], state["sensitive"], root_missing


def _fold_collector_status(
    collector: str, association: str, rejection: str | None
) -> tuple[str, str | None]:
    """Weaken association/rejection using one fixed collector status."""
    mapping = _BLOCKING_COLLECTOR_STATUS.get(collector)
    if mapping is None:
        if collector == "OK":
            return association, rejection
        mapping = ("UNVERIFIED", COLLECTOR_ERROR)
    mapped_association, mapped_rejection = mapping
    if mapped_association == "CONFLICT":
        association = "CONFLICT"
    elif mapped_association == "UNAVAILABLE":
        if association != "CONFLICT":
            association = "UNAVAILABLE"
    elif association == "VERIFIED":
        association = "UNVERIFIED"
    if mapped_rejection is not None and (
        rejection is None
        or rejection != ASSOCIATION_CONFLICT
        or mapped_rejection == ASSOCIATION_CONFLICT
    ):
        rejection = mapped_rejection
    return association, rejection


def _diagnostic_windows(value: Any) -> tuple[dict[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_OBSERVATIONS:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        display_id = item.get("display_id")
        window_id = item.get("window_id")
        window_type = item.get("window_type")
        if not _is_int(display_id) or display_id < 0:
            raise DisplayCollectorError(INVALID_DISPLAY)
        if not _is_int(window_id) or window_id < 0:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        if not _is_int(window_type) or window_type < 0:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        result.append(
            {
                "display_id": display_id,
                "window_id": window_id,
                "window_type": window_type,
                "root_available": item.get("root_available") is True,
            }
        )
    return tuple(result)


def _coerce_payload(raw: str | bytes | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, dict):
        # In-memory callers must obey the same wire-size ceiling as JSON/text
        # callers; otherwise an oversized dict would bypass the size gate.
        try:
            encoded = json.dumps(raw, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise DisplayCollectorError(MALFORMED_PAYLOAD) from exc
        if len(encoded) > MAX_PAYLOAD_BYTES:
            raise DisplayCollectorError(PAYLOAD_TOO_LARGE)
        return raw
    if isinstance(raw, str):
        encoded = raw.encode("utf-8")
    elif isinstance(raw, bytes):
        encoded = raw
    else:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise DisplayCollectorError(PAYLOAD_TOO_LARGE)
    try:
        payload = json.loads(encoded.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DisplayCollectorError(MALFORMED_PAYLOAD) from exc
    if not isinstance(payload, dict):
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    return payload


def validate_payload(
    raw: str | bytes | dict[str, Any],
    *,
    expected_correlation_id: str | None = None,
    expected_display_id: int | None = None,
    now: datetime | None = None,
    max_age_seconds: float = 5.0,
) -> ValidatedCollectorPayload:
    """Validate one collector payload and return a resolver-safe hierarchy.

    ``expected_correlation_id`` and ``expected_display_id`` should come from the
    existing observation correlation mechanism (``obs_...`` id and the
    transport's dynamically discovered scrcpy display). They are required by
    callers that already have them; the payload itself is still independently
    checked for positive, non-physical display identity.
    """
    payload = _coerce_payload(raw)
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None or reference.utcoffset() is None:
        reference = reference.replace(tzinfo=timezone.utc)
    reference = reference.astimezone(timezone.utc)
    try:
        max_age = float(max_age_seconds)
    except (TypeError, ValueError):
        max_age = 5.0
    max_age = max(1.0, min(max_age, 10.0))

    if payload.get("protocol_version") != PROTOCOL_VERSION:
        raise DisplayCollectorError(INVALID_PROTOCOL)

    envelope_association = payload.get("association_status")
    envelope_collector = payload.get("collector_status")
    if envelope_association not in ASSOCIATION_STATUSES:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    if not isinstance(envelope_collector, str) or not envelope_collector:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    envelope_collector = envelope_collector[:MAX_STATUS_CHARS]

    correlation_id = payload.get("correlation_id")
    if (
        not isinstance(correlation_id, str) or not correlation_id
        or not correlation_id.startswith("obs_")
        or len(correlation_id) > MAX_CORRELATION_CHARS
    ):
        raise DisplayCollectorError(MISSING_CORRELATION)
    if expected_correlation_id is not None and correlation_id != expected_correlation_id:
        raise DisplayCollectorError(CORRELATION_MISMATCH)

    display_id = payload.get("display_id")
    if not _is_int(display_id) or display_id <= 0:
        raise DisplayCollectorError(INVALID_DISPLAY)
    if expected_display_id is not None:
        if not _is_int(expected_display_id) or expected_display_id <= 0:
            raise DisplayCollectorError(INVALID_DISPLAY)
        if display_id != expected_display_id:
            raise DisplayCollectorError(DISPLAY_MISMATCH)

    width = payload.get("display_width")
    height = payload.get("display_height")
    if (
        not _is_int(width) or not _is_int(height)
        or width <= 0 or height <= 0
        or width > MAX_DISPLAY_DIMENSION or height > MAX_DISPLAY_DIMENSION
    ):
        raise DisplayCollectorError(INVALID_DISPLAY)
    if payload.get("display_metrics_source") != DISPLAY_METRICS_SOURCE:
        raise DisplayCollectorError(INVALID_DISPLAY)

    envelope_at = _parse_aware(payload.get("captured_at"))
    if envelope_at is None:
        raise DisplayCollectorError(INVALID_TIMESTAMP)
    envelope_age = (reference - envelope_at).total_seconds()
    if envelope_age < 0 or envelope_age > max_age:
        raise DisplayCollectorError(STALE_OBSERVATION)

    diagnostic_windows = _diagnostic_windows(payload.get("windows_seen"))
    observations_raw = payload.get("observations")
    if observations_raw is None:
        observations_raw = []
    if not isinstance(observations_raw, list):
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    if len(observations_raw) > MAX_OBSERVATIONS:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    # An unsupported/blocked collector can legitimately return no window
    # observations. It remains a diagnostic payload, never an actionable one.
    if not observations_raw and envelope_association == "VERIFIED" and envelope_collector == "OK":
        raise DisplayCollectorError(MALFORMED_PAYLOAD)

    observations: list[DisplayObservation] = []
    stamps: list[datetime] = []
    metadata_conflict = False
    combined_association = envelope_association
    combined_rejection: str | None = None
    combined_collector = envelope_collector
    if envelope_association == "CONFLICT":
        combined_rejection = ASSOCIATION_CONFLICT
    elif envelope_association == "UNAVAILABLE":
        combined_rejection = ASSOCIATION_UNAVAILABLE
    elif envelope_association == "UNVERIFIED":
        combined_rejection = UNVERIFIED_ASSOCIATION
    combined_association, combined_rejection = _fold_collector_status(
        envelope_collector, combined_association, combined_rejection
    )

    for item in observations_raw:
        if not isinstance(item, dict):
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        if item.get("protocol_version") != PROTOCOL_VERSION:
            raise DisplayCollectorError(INVALID_PROTOCOL)
        if item.get("correlation_id") != correlation_id:
            raise DisplayCollectorError(CORRELATION_MISMATCH)
        observation_display = item.get("display_id")
        if not _is_int(observation_display) or observation_display <= 0:
            raise DisplayCollectorError(INVALID_DISPLAY)
        if observation_display != display_id:
            raise DisplayCollectorError(DISPLAY_MISMATCH)

        item_width = item.get("display_width", width)
        item_height = item.get("display_height", height)
        if item_width != width or item_height != height:
            raise DisplayCollectorError(DISPLAY_MISMATCH)

        item_at = _parse_aware(item.get("captured_at"))
        if item_at is None:
            raise DisplayCollectorError(INVALID_TIMESTAMP)
        item_age = (reference - item_at).total_seconds()
        if item_age < 0 or item_age > max_age:
            raise DisplayCollectorError(STALE_OBSERVATION)
        if abs((item_at - envelope_at).total_seconds()) > max_age:
            raise DisplayCollectorError(STALE_OBSERVATION)
        stamps.append(item_at)

        window_id = item.get("window_id")
        window_type = item.get("window_type")
        if not _is_int(window_id) or window_id < 0:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        if not _is_int(window_type) or window_type < 0:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)

        association = item.get("association_status")
        collector_status = item.get("collector_status")
        if association not in ASSOCIATION_STATUSES:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        if not isinstance(collector_status, str) or not collector_status:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        collector_status = collector_status[:MAX_STATUS_CHARS]

        hierarchy = item.get("hierarchy")
        if isinstance(hierarchy, dict):
            if hierarchy.get("display_id") not in (None, display_id):
                metadata_conflict = True
            if hierarchy.get("correlation_id") not in (None, correlation_id):
                raise DisplayCollectorError(CORRELATION_MISMATCH)
            hierarchy_stamp = hierarchy.get("captured_at")
            if hierarchy_stamp is not None:
                parsed_hierarchy_stamp = _parse_aware(hierarchy_stamp)
                if parsed_hierarchy_stamp is None:
                    raise DisplayCollectorError(INVALID_TIMESTAMP)
                if abs((parsed_hierarchy_stamp - item_at).total_seconds()) > max_age:
                    raise DisplayCollectorError(STALE_OBSERVATION)
        elements, sensitive, root_missing = _flatten_hierarchy(
            hierarchy, width=width, height=height
        )
        if sensitive:
            raise DisplayCollectorError(SENSITIVE_SCREEN)

        bounds = _bounds_dict(item.get("window_bounds"), width, height)
        if bounds is None and collector_status == "OK":
            raise DisplayCollectorError(INVALID_BOUNDS)
        if root_missing and collector_status == "OK":
            collector_status = "MISSING_ROOT"

        observation_hierarchy = dict(hierarchy) if isinstance(hierarchy, dict) else {}
        observation_hierarchy["elements"] = elements
        observations.append(
            DisplayObservation(
                protocol_version=PROTOCOL_VERSION,
                correlation_id=correlation_id,
                captured_at=item["captured_at"],
                display_id=observation_display,
                window_id=window_id,
                window_type=window_type,
                window_bounds=bounds,
                hierarchy=observation_hierarchy,
                association_status=association,
                collector_status=collector_status,
                width=width,
                height=height,
            )
        )

    # Combine statuses. A single conflict, unavailable API, missing root,
    # disappearing window or collector error makes the whole payload diagnostic.
    if metadata_conflict:
        combined_association = "CONFLICT"
        combined_rejection = ASSOCIATION_CONFLICT
        combined_collector = "DISPLAY_CONFLICT"

    for observation in observations:
        status = observation.association_status
        collector = observation.collector_status
        if collector != "OK" and (
            combined_collector == "OK"
            or collector in {"MISSING_ROOT", "WINDOW_DISAPPEARED", "BLOCKED_SENSITIVE_SCREEN"}
        ):
            combined_collector = collector
        combined_association, combined_rejection = _fold_collector_status(
            collector, combined_association, combined_rejection
        )
        if status == "CONFLICT":
            combined_association = "CONFLICT"
            if combined_rejection is None:
                combined_rejection = ASSOCIATION_CONFLICT
        elif status == "UNAVAILABLE":
            if combined_association != "CONFLICT":
                combined_association = "UNAVAILABLE"
            if combined_rejection is None:
                combined_rejection = ASSOCIATION_UNAVAILABLE
        elif status == "UNVERIFIED":
            if combined_association == "VERIFIED":
                combined_association = "UNVERIFIED"
            if combined_rejection is None:
                combined_rejection = UNVERIFIED_ASSOCIATION

    actionable = (
        bool(observations)
        and combined_association == "VERIFIED"
        and combined_rejection is None
        and combined_collector == "OK"
    )
    if actionable and not any(observation.hierarchy["elements"] for observation in observations):
        raise DisplayCollectorError(INVALID_HIERARCHY)

    merged: list[dict[str, Any]] = []
    for observation in observations:
        for element in observation.hierarchy["elements"]:
            safe_element = dict(element)
            safe_element["element_id"] = f"w{observation.window_id}:{element['element_id']}"
            if not actionable:
                # Diagnostic-only: never expose coordinates from an unverified
                # window, even if the collector happened to include them.
                safe_element["bounds"] = None
            merged.append(safe_element)

    newest = max(stamps) if stamps else envelope_at
    association_token = (
        "verified" if actionable
        else "conflict" if combined_association == "CONFLICT"
        else "unavailable" if combined_association == "UNAVAILABLE"
        else "unverified"
    )
    hierarchy_result: dict[str, Any] = {
        "kind": "accessibility_tree",
        "protocol_version": PROTOCOL_VERSION,
        "display_id": display_id,
        "display_association": association_token,
        "elements": merged,
        "count": len(merged),
        "captured_at": newest.isoformat(),
        "correlation_id": correlation_id,
        "window_count": len(observations),
        "association_status": combined_association,
        "collector_status": combined_collector,
        "windows_seen": [dict(item) for item in diagnostic_windows],
    }
    if actionable:
        hierarchy_result["associated_display_id"] = display_id

    return ValidatedCollectorPayload(
        correlation_id=correlation_id,
        display_id=display_id,
        captured_at=newest.isoformat(),
        width=width,
        height=height,
        hierarchy=hierarchy_result,
        observations=tuple(observations),
        diagnostic_windows=diagnostic_windows,
        association_status=combined_association,
        collector_status=combined_collector,
        rejection_category=combined_rejection,
        actionable=actionable,
    )


__all__ = [
    "PROTOCOL_VERSION", "ASSOCIATION_STATUSES", "DISPLAY_METRICS_SOURCE",
    "VERIFIED", "UNVERIFIED", "CONFLICT", "UNAVAILABLE",
    "DisplayCollectorError", "DisplayObservation", "ValidatedCollectorPayload",
    "validate_payload",
]
