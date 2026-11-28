"""Phase 3C / 3C.1 — bounded, observation-only UI grounding for the pinned phone.

This module turns an already-correlated phone observation into *evidence-backed
UI candidates*. It never drives the device: there is no ``phone.tap``/``swipe``,
no coordinate execution, and no link into the autonomous action path. Wiring a
VALIDATED candidate into an action is explicitly Phase 3D work.

Phase 3C.1 fail-closed policy
-----------------------------

* Android 11's ``uiautomator dump`` cannot target a non-default display. The
  hidden display ID on a Phase 3C hierarchy is correlation metadata, **not**
  proof of which display produced the XML. A hierarchy is actionable only when
  it carries a verified display association (``display_association='verified'``
  with a matching ``associated_display_id``). No production component currently
  supplies that token; until an approved helper does, structural evidence is
  diagnostic-only and can never produce ``VALIDATED`` geometry.
* Real vision grounding is not verified end-to-end: the live router's redaction
  adapter stringifies structured image content, ``ModelCategory.VISION`` is a
  soft ranking signal rather than a hard capability filter, and the vision
  timeout is unused. The strictly-validated :class:`VisionGroundingAdapter` is
  retained as a seam, but :class:`GroundingResolver` must not call it to create
  actionable candidates. Screenshot-only and hybrid grounding therefore stay
  blocked in this phase. See ``docs/PHASE_3C_1_DISPLAY_ASSOCIATION_REPORT.md``.

Channels:

* **structural** — accessibility elements captured by
  :meth:`PhoneTransport.ui_hierarchy` (text, content description, resource ID,
  class, bounds, flags). Only fields the device actually returned are used.
* **vision** — :class:`VisionEngine.analyze_frame` on the correlated screenshot.
  All model output is treated as untrusted and strictly validated; the adapter
  is retained for future approved use but is not an actionable source here.

Fixed vocabulary
----------------

Statuses: ``VALIDATED``, ``AMBIGUOUS``, ``BLOCKED``, ``INVALID``.
Actionable geometry (bounds/center) is present **only** on ``VALIDATED``.

Coordinate convention
---------------------

All geometry is in **display pixels** with origin at the top-left, x increasing
to the right and y increasing downward. ``bounds`` is ``(left, top, right,
bottom)`` produced by Android's ``[l,t][r,b]`` accessibility bounds. The center
is ``((left + right) // 2, (top + bottom) // 2)`` integer division. This is the
same top-left pixel space used by ``adb shell input tap``; no scaling, clamping
or coordinate rewrite happens here. Out-of-range geometry is rejected, not
clamped.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Sequence

from ..camera.manager import Frame
from ..vision.engine import VisionEngine

# -- fixed vocabulary ------------------------------------------------------

VALIDATED = "VALIDATED"
AMBIGUOUS = "AMBIGUOUS"
BLOCKED = "BLOCKED"
INVALID = "INVALID"

R_STALE = "stale_observation"
R_CYCLE_REUSE = "cycle_reuse"
R_MISSING_CORRELATION = "missing_correlation_id"
R_DISPLAY_MISMATCH = "display_mismatch"
R_MISSING_DIMENSIONS = "missing_dimensions"
R_MALFORMED_HIERARCHY = "malformed_hierarchy"
R_INVALID_BOUNDS = "invalid_bounds"
R_OUT_OF_BOUNDS = "out_of_bounds"
R_NO_MATCH = "no_match"
R_AMBIGUOUS = "ambiguous_match"
R_CONFLICT = "conflicting_evidence"
R_LOW_CONFIDENCE = "low_confidence"
R_INVALID_VISION = "invalid_vision_response"
R_SENSITIVE = "sensitive_screen"
R_INVALID_TARGET = "invalid_target"
R_UNVERIFIED_ASSOCIATION = "unverified_display_association"
R_VISION_UNVERIFIED = "vision_capability_unverified"

_REJECTION_CATEGORIES = frozenset(
    {
        R_STALE, R_CYCLE_REUSE, R_MISSING_CORRELATION, R_DISPLAY_MISMATCH,
        R_MISSING_DIMENSIONS, R_MALFORMED_HIERARCHY, R_INVALID_BOUNDS,
        R_OUT_OF_BOUNDS, R_NO_MATCH, R_AMBIGUOUS, R_CONFLICT, R_LOW_CONFIDENCE,
        R_INVALID_VISION, R_SENSITIVE, R_INVALID_TARGET,
        R_UNVERIFIED_ASSOCIATION, R_VISION_UNVERIFIED,
    }
)

#: The only hierarchy association token treated as verified. No production
#: component emits it on Android 11; it exists so an approved, display-aware
#: collector can opt in without another architecture change later.
_VERIFIED_ASSOCIATION = "verified"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8"
_MAX_VISION_CANDIDATES = 10
_MAX_FIELD_CHARS = 200

# Sensitive-screen denial. Text is never logged, only the fixed category. The
# pattern mirrors the fail-closed vocabulary used by the phone task executor so
# grounding cannot read a screen that action execution itself would refuse.
_SENSITIVE_UI = re.compile(
    r"(?i)\b(?:bank|banking|upi|pay|payment|payments|paytm|phonepe|google pay|"
    r"paypal|wallet|transfer|finance|invest|trading|purchase|buy now|"
    r"checkout|subscribe|subscription|account balance|credit card|"
    r"device admin|factory reset|bootloader|developer options|"
    r"delete account|password|credential|private message|messages?|send|"
    r"post|reply|comment|share|tweet|install|uninstall|permission|"
    r"login|auth)\b"
)
_PACKAGE_IN_TEXT = re.compile(
    r"(?:package|component)[=:\s]+([A-Za-z][A-Za-z0-9_.]+)", re.I
)
_SENSITIVE_PACKAGE = re.compile(
    r"(?i)(?:^|\.)(?:bank|banking|upi|payment|payments|paytm|phonepe|wallet|"
    r"finance|password|credential|account|login|auth)|"
    r"(?:whatsapp|telegram|messenger|gmail|outlook|sms|mms|deviceadmin|"
    r"device_admin|permission|packageinstaller|settings)"
)


class GroundingRejected(Exception):
    """A fail-closed rejection carrying only a fixed category, never raw text."""

    def __init__(self, category: str) -> None:
        self.category = category if category in _REJECTION_CATEGORIES else INVALID
        super().__init__(self.category)


# -- input / policy contracts ---------------------------------------------

@dataclass(frozen=True)
class ObservationBundle:
    """One Phase 3B-correlated observation used as grounding evidence.

    ``screenshot_png`` is the raw correlated PNG (needed only by the vision
    channel). ``hierarchy`` is the dict returned by
    :meth:`PhoneTransport.ui_hierarchy`. Both must carry the same correlation
    id, display id and timezone-aware UTC timestamp; the resolver verifies it.
    """

    correlation_id: str
    display_id: int
    captured_at: str
    width: int
    height: int
    hierarchy: dict[str, Any] = field(default_factory=dict)
    screenshot_png: bytes = b""
    ui_tree: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GroundingFreshness:
    """Strict, separate freshness policy for grounding.

    Default maximum observation age is 5 seconds and is hard-bounded to 1-10
    seconds. Values outside the range are clamped to the nearest bound so a
    misconfiguration can never make grounding accept stale evidence.
    """

    max_age_seconds: float = 5.0
    max_capture_window_seconds: float = 5.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "max_age_seconds", _bounded(self.max_age_seconds, 1.0, 10.0, 5.0)
        )
        object.__setattr__(
            self, "max_capture_window_seconds",
            _bounded(self.max_capture_window_seconds, 1.0, 10.0, 5.0),
        )


def _bounded(value: Any, low: float, high: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


# -- result contract -------------------------------------------------------

@dataclass(frozen=True)
class GroundedCandidate:
    """Identity of one candidate. Never carries actionable geometry."""

    element_id: str
    text: str
    content_description: str
    resource_id: str
    class_name: str
    source: str
    confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "element_id": self.element_id,
            "text": self.text,
            "content_description": self.content_description,
            "resource_id": self.resource_id,
            "class_name": self.class_name,
            "source": self.source,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class GroundedResult:
    """Validated grounding output with status and fixed rejection category."""

    status: str
    correlation_id: str | None
    display_id: int | None
    captured_at: str | None
    candidates: tuple[GroundedCandidate, ...] = ()
    rejection_category: str | None = None
    bounds: tuple[int, int, int, int] | None = None
    center: tuple[int, int] | None = None
    evidence: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in (VALIDATED, AMBIGUOUS, BLOCKED, INVALID):
            raise ValueError("unsupported grounding status")
        if self.rejection_category is not None and (
            self.rejection_category not in _REJECTION_CATEGORIES
        ):
            raise ValueError("unsupported rejection category")
        if self.status != VALIDATED and (
            self.bounds is not None or self.center is not None
        ):
            raise ValueError("actionable geometry is only valid for VALIDATED results")
        if self.status == VALIDATED and (self.bounds is None or self.center is None):
            raise ValueError("VALIDATED results require bounds and center")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": self.status,
            "correlation_id": self.correlation_id,
            "display_id": self.display_id,
            "captured_at": self.captured_at,
            "rejection_category": self.rejection_category,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "evidence": list(self.evidence),
        }
        if self.status == VALIDATED:
            result["bounds"] = list(self.bounds or ())
            result["center"] = list(self.center or ())
        return result


# -- evidence helpers ------------------------------------------------------

@dataclass(frozen=True)
class UiElement:
    element_id: str
    text: str
    content_description: str
    resource_id: str
    class_name: str
    bounds: tuple[int, int, int, int] | None
    clickable: bool
    enabled: bool
    focused: bool
    scrollable: bool
    password: bool


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value[:_MAX_FIELD_CHARS]


def _flag(value: Any) -> bool:
    return value is True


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


def _elements_from_hierarchy(hierarchy: dict[str, Any]) -> tuple[UiElement, ...]:
    raw = hierarchy.get("elements")
    if not isinstance(raw, list):
        raise GroundingRejected(R_MALFORMED_HIERARCHY)
    elements: list[UiElement] = []
    for item in raw:
        if not isinstance(item, dict):
            raise GroundingRejected(R_MALFORMED_HIERARCHY)
        element_id = item.get("element_id")
        if not isinstance(element_id, str) or not element_id:
            raise GroundingRejected(R_MALFORMED_HIERARCHY)
        bounds: tuple[int, int, int, int] | None = None
        raw_bounds = item.get("bounds")
        if raw_bounds is not None:
            if not isinstance(raw_bounds, dict):
                raise GroundingRejected(R_MALFORMED_HIERARCHY)
            try:
                bounds = (
                    int(raw_bounds["left"]), int(raw_bounds["top"]),
                    int(raw_bounds["right"]), int(raw_bounds["bottom"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise GroundingRejected(R_MALFORMED_HIERARCHY) from exc
        password = _flag(item.get("password"))
        elements.append(
            UiElement(
                element_id=element_id,
                text="" if password else _clean_text(item.get("text")),
                content_description=(
                    "" if password else _clean_text(item.get("content_description"))
                ),
                resource_id=_clean_text(item.get("resource_id")),
                class_name=_clean_text(item.get("class_name")),
                bounds=bounds,
                clickable=_flag(item.get("clickable")),
                enabled=_flag(item.get("enabled")),
                focused=_flag(item.get("focused")),
                scrollable=_flag(item.get("scrollable")),
                password=password,
            )
        )
    return tuple(elements)


def _validate_bounds(
    bounds: tuple[int, int, int, int] | None, width: int, height: int
) -> tuple[int, int]:
    if (
        bounds is None or len(bounds) != 4
        or any(isinstance(v, bool) or not isinstance(v, int) for v in bounds)
    ):
        raise GroundingRejected(R_INVALID_BOUNDS)
    left, top, right, bottom = bounds
    if left < 0 or top < 0 or right <= left or bottom <= top:
        raise GroundingRejected(R_INVALID_BOUNDS)
    if right > width or bottom > height:
        raise GroundingRejected(R_OUT_OF_BOUNDS)
    center = ((left + right) // 2, (top + bottom) // 2)
    if not (0 <= center[0] < width and 0 <= center[1] < height):
        raise GroundingRejected(R_OUT_OF_BOUNDS)
    return center


def _sensitive_text(bundle: ObservationBundle, elements: Sequence[UiElement]) -> bool:
    parts: list[str] = []
    for source in (bundle.ui_tree, bundle.hierarchy):
        if not isinstance(source, dict):
            continue
        for key in ("windows", "elements"):
            values = source.get(key)
            if not isinstance(values, list):
                continue
            for value in values:
                if isinstance(value, dict):
                    parts.extend(
                        _clean_text(value.get(name))
                        for name in ("title", "attrs", "text", "content_description")
                    )
    parts.extend(element.text for element in elements)
    parts.extend(element.content_description for element in elements)
    joined = " ".join(part for part in parts if part)
    if _SENSITIVE_UI.search(joined):
        return True
    for match in _PACKAGE_IN_TEXT.finditer(joined):
        if _SENSITIVE_PACKAGE.search(match.group(1)):
            return True
    return False


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _match_element(element: UiElement, target: str) -> bool:
    if target == _normalize(element.text):
        return True
    if target == _normalize(element.content_description):
        return True
    if element.resource_id and target == element.resource_id.casefold():
        return True
    return False


def _validate_freshness(
    bundle: ObservationBundle,
    policy: GroundingFreshness,
    *,
    now: datetime,
    used_cycles: set[str] | None,
) -> None:
    correlation_id = bundle.correlation_id
    if (
        not isinstance(correlation_id, str) or not correlation_id
        or not correlation_id.startswith("obs_")
    ):
        raise GroundingRejected(R_MISSING_CORRELATION)
    if used_cycles is not None and correlation_id in used_cycles:
        raise GroundingRejected(R_CYCLE_REUSE)

    if isinstance(bundle.display_id, bool) or not isinstance(bundle.display_id, int) \
            or bundle.display_id <= 0:
        raise GroundingRejected(R_DISPLAY_MISMATCH)

    shot_at = _parse_aware(bundle.captured_at)
    hierarchy = bundle.hierarchy
    if not isinstance(hierarchy, dict):
        raise GroundingRejected(R_MALFORMED_HIERARCHY)
    hierarchy_at = _parse_aware(hierarchy.get("captured_at"))
    if shot_at is None or hierarchy_at is None:
        raise GroundingRejected(R_STALE)
    if hierarchy.get("correlation_id") != correlation_id:
        raise GroundingRejected(R_MISSING_CORRELATION)
    if hierarchy.get("display_id") != bundle.display_id:
        raise GroundingRejected(R_DISPLAY_MISMATCH)

    if (
        isinstance(bundle.width, bool) or not isinstance(bundle.width, int)
        or isinstance(bundle.height, bool) or not isinstance(bundle.height, int)
        or bundle.width <= 0 or bundle.height <= 0
    ):
        raise GroundingRejected(R_MISSING_DIMENSIONS)

    shot_age = (now - shot_at).total_seconds()
    hierarchy_age = (now - hierarchy_at).total_seconds()
    if (
        shot_age < 0 or shot_age > policy.max_age_seconds
        or hierarchy_age < 0 or hierarchy_age > policy.max_age_seconds
        or abs((shot_at - hierarchy_at).total_seconds())
        > policy.max_capture_window_seconds
    ):
        raise GroundingRejected(R_STALE)


def _association_state(bundle: ObservationBundle) -> str:
    """Classify structural display association: verified/conflict/unverified.

    The hierarchy display ID alone is correlation metadata, never proof of the
    display that produced the XML. Verification requires an explicit token and
    a positive associated display ID equal to the correlated observation's
    display. Missing or malformed fields fail closed as unverified; a verified
    token that names a different display is a conflict.
    """
    hierarchy = bundle.hierarchy
    if not isinstance(hierarchy, dict):
        return "unverified"
    if hierarchy.get("display_association") != _VERIFIED_ASSOCIATION:
        return "unverified"
    associated = hierarchy.get("associated_display_id")
    if isinstance(associated, bool) or not isinstance(associated, int) or associated <= 0:
        return "unverified"
    if associated != bundle.display_id:
        return "conflict"
    return "verified"


# -- vision channel --------------------------------------------------------

def _png_to_jpeg(png: bytes) -> bytes:
    """Convert a PNG screenshot to JPEG using the project's OpenCV dependency.

    Imported lazily so structural-only grounding works without a camera stack.
    Fail closed when the codec is unavailable or the output is not a JPEG.
    """
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise GroundingRejected(R_INVALID_VISION) from exc
    try:
        array = np.frombuffer(png, dtype=np.uint8)
        image = cv2.imdecode(array, cv2.IMREAD_COLOR)
        if image is None:
            raise GroundingRejected(R_INVALID_VISION)
        ok, encoded = cv2.imencode(
            ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 90]
        )
    except GroundingRejected:
        raise
    except Exception as exc:  # noqa: BLE001 - codec errors must fail closed
        raise GroundingRejected(R_INVALID_VISION) from exc
    if not ok:
        raise GroundingRejected(R_INVALID_VISION)
    jpeg = encoded.tobytes()
    if not jpeg.startswith(_JPEG_SIGNATURE):
        raise GroundingRejected(R_INVALID_VISION)
    return jpeg


@dataclass(frozen=True)
class VisionCandidate:
    text: str
    bounds: tuple[int, int, int, int]
    confidence: float


class VisionGroundingAdapter:
    """Wraps the existing :class:`VisionEngine` with strict response validation.

    The engine itself is not modified: a PNG screenshot becomes a JPEG
    :class:`Frame`, ``analyze_frame`` is called with a bounded JSON-only prompt,
    and the free-form reply is parsed and validated as untrusted data. A model
    can never supply a resource ID, class name or an executable coordinate.
    """

    def __init__(
        self,
        engine: VisionEngine,
        *,
        converter: Callable[[bytes], bytes] | None = None,
        min_confidence: float = 0.7,
    ) -> None:
        self._engine = engine
        self._converter = converter or _png_to_jpeg
        self._min_confidence = _bounded(min_confidence, 0.0, 1.0, 0.7)

    def locate(
        self, bundle: ObservationBundle, target: str
    ) -> tuple[VisionCandidate, ...]:
        if not bundle.screenshot_png.startswith(_PNG_SIGNATURE):
            raise GroundingRejected(R_INVALID_VISION)
        jpeg = self._converter(bundle.screenshot_png)
        if not isinstance(jpeg, bytes) or not jpeg.startswith(_JPEG_SIGNATURE):
            raise GroundingRejected(R_INVALID_VISION)
        frame = Frame(
            jpeg=jpeg,
            size=(bundle.width, bundle.height),
            captured_at=bundle.captured_at,
        )
        prompt = (
            "Locate UI element: " + target[:_MAX_FIELD_CHARS] + ". "
            "Return ONLY JSON: {\"candidates\":[{\"text\":string,"
            "\"bounds\":[left,top,right,bottom],\"confidence\":number}]}. "
            "Bounds are display pixels with top-left origin. Coordinates must "
            "be within the image. Do not invent resource IDs or classes. "
            "Return at most 10 candidates. If unsure, return an empty list."
        )
        observation = self._engine.analyze_frame(frame, prompt, mode="phone_grounding")
        return self._parse(observation.description, bundle)

    def _parse(
        self, description: str, bundle: ObservationBundle
    ) -> tuple[VisionCandidate, ...]:
        if not isinstance(description, str) or not description:
            raise GroundingRejected(R_INVALID_VISION)
        try:
            payload = json.loads(description)
        except (ValueError, TypeError) as exc:
            raise GroundingRejected(R_INVALID_VISION) from exc
        if not isinstance(payload, dict):
            raise GroundingRejected(R_INVALID_VISION)
        raw_candidates = payload.get("candidates")
        if not isinstance(raw_candidates, list):
            raise GroundingRejected(R_INVALID_VISION)
        if len(raw_candidates) > _MAX_VISION_CANDIDATES:
            raise GroundingRejected(R_INVALID_VISION)

        candidates: list[VisionCandidate] = []
        for item in raw_candidates:
            if not isinstance(item, dict):
                raise GroundingRejected(R_INVALID_VISION)
            raw_bounds = item.get("bounds")
            if (
                not isinstance(raw_bounds, list) or len(raw_bounds) != 4
                or any(isinstance(v, bool) or not isinstance(v, int) for v in raw_bounds)
            ):
                raise GroundingRejected(R_INVALID_VISION)
            bounds = tuple(raw_bounds)
            _validate_bounds(bounds, bundle.width, bundle.height)
            confidence = item.get("confidence")
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                raise GroundingRejected(R_INVALID_VISION)
            number = float(confidence)
            if not 0.0 <= number <= 1.0:
                raise GroundingRejected(R_INVALID_VISION)
            if number < self._min_confidence:
                continue
            candidates.append(
                VisionCandidate(
                    text=_clean_text(item.get("text")),
                    bounds=bounds,
                    confidence=number,
                )
            )
        return tuple(candidates)


# -- resolver --------------------------------------------------------------

class GroundingResolver:
    """Resolve a target into evidence-backed, observation-only candidates."""

    def __init__(
        self,
        *,
        freshness: GroundingFreshness | None = None,
        vision: VisionGroundingAdapter | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.freshness = freshness or GroundingFreshness()
        self.vision = vision
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._used_cycles: set[str] = set()
        self._lock = threading.Lock()

    def _reject(
        self, bundle: ObservationBundle, category: str, evidence: str
    ) -> GroundedResult:
        return GroundedResult(
            status=BLOCKED,
            correlation_id=bundle.correlation_id,
            display_id=bundle.display_id,
            captured_at=bundle.captured_at,
            rejection_category=category,
            evidence=(evidence,),
        )

    @staticmethod
    def _candidate(
        element: UiElement, source: str, confidence: float | None = None
    ) -> GroundedCandidate:
        return GroundedCandidate(
            element_id=element.element_id,
            text=element.text,
            content_description=element.content_description,
            resource_id=element.resource_id,
            class_name=element.class_name,
            source=source,
            confidence=confidence,
        )

    @staticmethod
    def _diagnostic_candidate(element: UiElement) -> GroundedCandidate:
        """Unverified structural diagnostic: no free text and no geometry.

        Accessibility text can be sensitive even when Android does not mark a
        node as a password. Diagnostics therefore carry only the bounded element
        id/resource id/class identity and never the raw text or description.
        """
        return GroundedCandidate(
            element_id=element.element_id,
            text="",
            content_description="",
            resource_id=element.resource_id,
            class_name=element.class_name,
            source="structural_unverified",
        )

    def resolve(self, target: str, bundle: ObservationBundle) -> GroundedResult:
        if not isinstance(target, str) or not target.strip():
            return GroundedResult(
                status=INVALID,
                correlation_id=bundle.correlation_id,
                display_id=bundle.display_id,
                captured_at=bundle.captured_at,
                rejection_category=R_INVALID_TARGET,
                evidence=("empty_target",),
            )
        normalized = _normalize(target)

        with self._lock:
            try:
                _validate_freshness(
                    bundle, self.freshness,
                    now=self._clock(), used_cycles=self._used_cycles,
                )
                elements = _elements_from_hierarchy(bundle.hierarchy)
                if _sensitive_text(bundle, elements):
                    raise GroundingRejected(R_SENSITIVE)
            except GroundingRejected as exc:
                return self._reject(bundle, exc.category, exc.category)

            # Consume the cycle only after it passed freshness and safety, so a
            # rejected observation never blocks a later, legitimate one.
            self._used_cycles.add(bundle.correlation_id)

        matches = [
            element for element in elements
            if element.clickable and _match_element(element, normalized)
        ]

        association = _association_state(bundle)
        if association == "conflict":
            return self._reject(bundle, R_CONFLICT, "associated_display_conflict")

        if association != "verified":
            # Diagnostic-only. No bounds and no center can be emitted here: an
            # unverified hierarchy is never proof of hidden-display geometry.
            # The matched identities are kept with free text redacted so an
            # operator can still inspect what was observed without exposing
            # accessibility text or actionable coordinates.
            return GroundedResult(
                status=BLOCKED,
                correlation_id=bundle.correlation_id,
                display_id=bundle.display_id,
                captured_at=bundle.captured_at,
                rejection_category=R_UNVERIFIED_ASSOCIATION,
                candidates=tuple(
                    self._diagnostic_candidate(element) for element in matches
                ),
                evidence=("display_association_unverified",),
            )

        if len(matches) == 1:
            element = matches[0]
            try:
                center = _validate_bounds(element.bounds, bundle.width, bundle.height)
            except GroundingRejected as exc:
                return self._reject(bundle, exc.category, exc.category)
            return GroundedResult(
                status=VALIDATED,
                correlation_id=bundle.correlation_id,
                display_id=bundle.display_id,
                captured_at=bundle.captured_at,
                candidates=(self._candidate(element, "structural"),),
                bounds=element.bounds,
                center=center,
                evidence=("single_verified_structural_match",),
            )

        if len(matches) > 1:
            return GroundedResult(
                status=AMBIGUOUS,
                correlation_id=bundle.correlation_id,
                display_id=bundle.display_id,
                captured_at=bundle.captured_at,
                candidates=tuple(
                    self._candidate(element, "structural") for element in matches
                ),
                rejection_category=R_AMBIGUOUS,
                evidence=("multiple_structural_matches", "vision_unverified"),
            )

        # Verified association but no structural match. Vision cannot be an
        # actionable source in this phase: the live router has no hard VISION
        # capability filter, its redaction adapter stringifies structured image
        # content, and the vision timeout is unused. Fail closed without even
        # calling the model, so a text-only backend can never supply geometry.
        if self.vision is not None:
            return self._reject(
                bundle, R_VISION_UNVERIFIED, "vision_capability_unverified"
            )
        return self._reject(bundle, R_NO_MATCH, "no_structural_match")


__all__ = [
    "AMBIGUOUS", "BLOCKED", "INVALID", "VALIDATED",
    "GroundedCandidate", "GroundedResult", "GroundingFreshness",
    "GroundingRejected", "ObservationBundle", "VisionGroundingAdapter",
    "VisionCandidate", "GroundingResolver",
]
