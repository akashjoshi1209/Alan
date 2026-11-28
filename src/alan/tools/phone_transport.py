"""Pinned ADB transport for the hidden phone display.

This module is the only place in Alan that starts an ADB subprocess. Every call
is built from the pinned serial and an explicit allowlisted argument list: there
is no shell, no user-controlled executable, and no route to any other Android
device. Input and screenshots always target the dynamically discovered scrcpy
virtual display; if that display is missing or ambiguous, the operation fails
closed instead of touching the physical screen.

The transport deliberately does not open the gate itself. ``scripts/phone-gate.ps1``
remains the single preparer of the hidden room (scrcpy, PhoneBox, Iriun); this
module observes and drives that room once it exists.
"""

from __future__ import annotations

import json
import re
import struct
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import DATA_DIR, PHONE_PINNED_SERIAL
from ..interfaces.types import new_id, redact, utcnow
from .phone_display_collector import (
    ASSOCIATION_CONFLICT,
    MALFORMED_PAYLOAD,
    MAX_PAYLOAD_BYTES,
    PAYLOAD_TOO_LARGE,
    DisplayCollectorError,
    ValidatedCollectorPayload,
    validate_payload,
)

#: A backlog of observations is never useful evidence. Keeping it small means a
#: missed executor cycle fails closed instead of replaying stale UI state later.
_MAX_QUEUED_COLLECTOR_PAYLOADS = 4

#: Phase 3D-D wire contract. The instrumentation host prints exactly one bounded
#: JSON object between these sentinels; all other stdout is diagnostics only and
#: is discarded before JSON parsing.
_COLLECTOR_JSON_START = b"__ALAN_COLLECTOR_JSON__"
_COLLECTOR_JSON_END = b"__ALAN_COLLECTOR_END__"
_COLLECTOR_TEST_CLASS = (
    "com.alan.phone.displaycollector.DisplayCollectorInstrumentationTest#collect"
)
_COLLECTOR_RUNNER = (
    "com.alan.phone.displaycollector.test/androidx.test.runner.AndroidJUnitRunner"
)
# Headroom covers instrumentation status lines only. Payload JSON is still held
# to the stricter Phase 3D-B ceiling by validate_payload().
_MAX_COLLECTOR_OUTPUT_BYTES = MAX_PAYLOAD_BYTES + 16_384
_CORRELATION_RE = re.compile(r"^obs_[A-Za-z0-9_-]{1,116}$")
_CREDENTIAL_FIELD_NAMES = frozenset(
    {
        "credential", "credentials", "password", "passwd", "pwd", "token",
        "secret", "secrets", "api_key", "apikey", "authorization", "auth",
        "cvv", "otp", "pin", "passphrase", "private_key", "privatekey",
    }
)
_MAX_CREDENTIAL_SCAN_NODES = 50_000
_MAX_CREDENTIAL_SCAN_DEPTH = 20

#: Public alias so callers and tests can name the one allowed device without
#: reaching into the config module. The value itself still comes from config.
PINNED_SERIAL = PHONE_PINNED_SERIAL


@dataclass(frozen=True)
class PhoneDisplay:
    """A discovered virtual display, never a hardcoded display number."""

    id: int
    name: str


class PhoneError(Exception):
    """Structured, log-safe phone failure."""

    category = "phone_error"

    def __init__(
        self,
        message: str,
        category: str | None = None,
        *,
        display_id: int | None = None,
    ) -> None:
        self.category = category or self.category
        self.display_id = display_id
        # ADB stderr can echo typed text or tokens. Keep the message usable but
        # never let an operator's private input reach a trace or log line.
        self.message = redact(str(message))
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.category,
            "message": self.message,
            "display_id": self.display_id,
        }


class PhoneAdbMissing(PhoneError):
    category = "adb_missing"


class PhoneUnauthorized(PhoneError):
    category = "unauthorized"


class PhoneSerialMismatch(PhoneUnauthorized):
    """ADB answered with a serial other than the pinned device."""

    category = "serial_mismatch"


class PhoneDisconnected(PhoneError):
    category = "disconnected"


class PhoneTimeout(PhoneError):
    category = "timeout"


class PhoneCommandError(PhoneError):
    category = "adb_error"


class CollectorBridgeError(PhoneError):
    """Base for fixed, log-safe source-only collector bridge failures."""


class CollectorNoOutput(CollectorBridgeError):
    category = "collector_no_output"


class CollectorCrashed(CollectorBridgeError):
    category = "collector_crash"


class CollectorUnavailable(CollectorBridgeError):
    category = "collector_unavailable"


class CollectorQueueFull(CollectorBridgeError):
    category = "collector_queue_full"


class CollectorCredentialLeakage(CollectorBridgeError):
    category = "credential_leakage"


class PhoneDisplayNotFound(PhoneError):
    category = "display_missing"


_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")

# Android's ``input text`` treats spaces specially and a handful of characters
# as shell/parser metacharacters. The transport has no shell, but keeping the
# alphabet narrow also prevents %-format surprises inside the Input shell app.
_TEXT_RE = re.compile(r"^[A-Za-z0-9_.@+:/ -]+$")

_KEY_ALIASES = {
    "BACK": "KEYCODE_BACK",
    "HOME": "KEYCODE_HOME",
    "ENTER": "KEYCODE_ENTER",
    "ESC": "KEYCODE_ESCAPE",
    "ESCAPE": "KEYCODE_ESCAPE",
    "DEL": "KEYCODE_DEL",
    "DELETE": "KEYCODE_FORWARD_DEL",
    "TAB": "KEYCODE_TAB",
    "SPACE": "KEYCODE_SPACE",
    "MENU": "KEYCODE_MENU",
    "POWER": "KEYCODE_POWER",
    "VOLUME_UP": "KEYCODE_VOLUME_UP",
    "VOLUME_DOWN": "KEYCODE_VOLUME_DOWN",
    "VOLUME_MUTE": "KEYCODE_VOLUME_MUTE",
    "PLAY_PAUSE": "KEYCODE_MEDIA_PLAY_PAUSE",
    "NEXT": "KEYCODE_MEDIA_NEXT",
    "PREVIOUS": "KEYCODE_MEDIA_PREVIOUS",
    "UP": "KEYCODE_DPAD_UP",
    "DOWN": "KEYCODE_DPAD_DOWN",
    "LEFT": "KEYCODE_DPAD_LEFT",
    "RIGHT": "KEYCODE_DPAD_RIGHT",
}


def _as_int(value: Any, name: str, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PhoneCommandError(f"{name} must be an integer", "invalid_argument")
    if not low <= value <= high:
        raise PhoneCommandError(
            f"{name} must be between {low} and {high}", "invalid_argument"
        )
    return value


def validate_package(package: Any) -> str:
    """Accept only a real Android package name, never a command fragment."""
    if not isinstance(package, str) or not _PACKAGE_RE.fullmatch(package):
        raise PhoneCommandError("invalid Android package name", "invalid_argument")
    return package


def validate_key(name: Any) -> str:
    """Map a small alias set to KEYCODE_*; refuse everything else."""
    if not isinstance(name, str):
        raise PhoneCommandError("key must be a string", "invalid_argument")
    key = _KEY_ALIASES.get(name.strip().upper())
    if key is None:
        raise PhoneCommandError("key is not in the allowlist", "invalid_argument")
    return key


def validate_text(text: Any) -> str:
    """Validate typed text without ever echoing it in an error."""
    if not isinstance(text, str) or not text or len(text) > 200:
        raise PhoneCommandError("text must be 1-200 characters", "invalid_argument")
    if not _TEXT_RE.fullmatch(text) or any(ord(ch) < 32 for ch in text):
        raise PhoneCommandError("text contains unsupported characters", "invalid_argument")
    return text.replace(" ", "%s")


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_dimensions(raw: bytes) -> tuple[int, int]:
    """Read width/height from the captured PNG's IHDR chunk; never guess."""
    if len(raw) < 24 or not raw.startswith(_PNG_SIGNATURE):
        raise PhoneCommandError("hidden display returned a non-PNG image", "screenshot_invalid")
    if raw[12:16] != b"IHDR":
        raise PhoneCommandError("hidden display returned a PNG without IHDR", "screenshot_invalid")
    width, height = struct.unpack(">II", raw[16:24])
    if width <= 0 or height <= 0:
        raise PhoneCommandError("hidden display returned invalid PNG dimensions", "screenshot_invalid")
    return width, height


def _observation_stamp(correlation_id: str | None) -> tuple[str, str]:
    """Echo the caller's ID or mint one, and stamp timezone-aware UTC time."""
    return utcnow().isoformat(), correlation_id or new_id("obs_")


def _collector_correlation(correlation_id: Any) -> str:
    """Accept only a short, opaque ``obs_`` id minted by this process."""
    if not isinstance(correlation_id, str) or not _CORRELATION_RE.fullmatch(correlation_id):
        raise PhoneCommandError("invalid collector correlation id", "invalid_argument")
    return correlation_id


def _extract_collector_json(raw: bytes) -> bytes:
    """Return only the sentinel-delimited payload; discard ADB diagnostics."""
    start = raw.find(_COLLECTOR_JSON_START)
    if start < 0:
        raise CollectorNoOutput("collector produced no JSON payload")
    body_start = start + len(_COLLECTOR_JSON_START)
    end = raw.find(_COLLECTOR_JSON_END, body_start)
    if end < 0:
        raise CollectorNoOutput("collector JSON payload is incomplete")
    if raw.find(_COLLECTOR_JSON_START, body_start) >= 0:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    tail = end + len(_COLLECTOR_JSON_END)
    if raw.find(_COLLECTOR_JSON_END, tail) >= 0:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    body = raw[body_start:end]
    if not body or b"\n" in body or b"\r" in body:
        raise DisplayCollectorError(MALFORMED_PAYLOAD)
    return body


def _assert_no_credential_fields(payload: Any) -> None:
    """Reject named credential fields before the payload reaches validation.

    The collector itself redacts password text. This is a second, fixed-vocabulary
    gate for a malformed or hostile collector: no key that names a credential is
    admitted, and no raw value is ever included in the rejection.
    """
    stack: list[tuple[Any, int]] = [(payload, 0)]
    visited = 0
    while stack:
        value, depth = stack.pop()
        visited += 1
        if visited > _MAX_CREDENTIAL_SCAN_NODES or depth > _MAX_CREDENTIAL_SCAN_DEPTH:
            raise DisplayCollectorError(MALFORMED_PAYLOAD)
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise DisplayCollectorError(MALFORMED_PAYLOAD)
                lowered = key.casefold()
                if lowered in _CREDENTIAL_FIELD_NAMES:
                    # The Android collector always emits a boolean ``password``
                    # flag. A string there would be actual field content.
                    if lowered == "password" and isinstance(item, bool):
                        continue
                    raise CollectorCredentialLeakage(
                        "collector payload contains a credential field"
                    )
                stack.append((item, depth + 1))
        elif isinstance(value, list):
            for item in value:
                stack.append((item, depth + 1))


# Structural extraction bounds. Accessibility dumps on a busy screen can be
# large; a fixed ceiling keeps a stuck device from exhausting memory. The
# command itself is a fixed allowlisted argv -- no tool argument reaches it.
_MAX_HIERARCHY_BYTES = 2_000_000
_MAX_HIERARCHY_ELEMENTS = 500
_BOUNDS_RE = re.compile(r"^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$")
_TRUE_FLAGS = frozenset({"true", "1"})


def _parse_bounds(raw: str | None) -> dict[str, int] | None:
    """Parse Android ``[l,t][r,b]`` bounds; return None when unusable."""
    if not raw:
        return None
    match = _BOUNDS_RE.fullmatch(raw.strip())
    if match is None:
        return None
    left, top, right, bottom = (int(part) for part in match.groups())
    return {"left": left, "top": top, "right": right, "bottom": bottom}


def _parse_ui_hierarchy(raw: bytes) -> list[dict[str, Any]]:
    """Parse an ``uiautomator dump`` XML document into bounded elements.

    Only attributes that Android actually returned are copied. Missing fields
    stay empty strings/False so downstream grounding cannot mistake a default
    for a confirmed accessibility property. Password-field text is blanked here
    so a credential can never reach a result or log line.
    """
    if len(raw) > _MAX_HIERARCHY_BYTES:
        raise PhoneCommandError("accessibility hierarchy is too large", "ui_hierarchy_too_large")
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise PhoneCommandError("accessibility hierarchy is not UTF-8", "ui_hierarchy_invalid") from exc
    # uiautomator appends a status line after the XML; keep only the document.
    closing = "</hierarchy>"
    end = text.find(closing)
    if end < 0:
        raise PhoneCommandError("accessibility hierarchy has no root", "ui_hierarchy_invalid")
    try:
        root = ET.fromstring(text[: end + len(closing)])
    except ET.ParseError as exc:
        raise PhoneCommandError("accessibility hierarchy is malformed", "ui_hierarchy_invalid") from exc
    if root.tag != "hierarchy":
        raise PhoneCommandError("accessibility hierarchy has an unexpected root", "ui_hierarchy_invalid")

    elements: list[dict[str, Any]] = []
    for index, node in enumerate(root.iter("node")):
        attrs = node.attrib
        if len(elements) >= _MAX_HIERARCHY_ELEMENTS:
            raise PhoneCommandError("accessibility hierarchy has too many elements", "ui_hierarchy_too_large")
        is_password = str(attrs.get("password", "")).casefold() in _TRUE_FLAGS

        def flag(name: str) -> bool:
            return str(attrs.get(name, "")).casefold() in _TRUE_FLAGS

        elements.append({
            "element_id": f"el_{index:03d}",
            "text": "" if is_password else str(attrs.get("text", "")),
            "content_description": "" if is_password else str(attrs.get("content-desc", "")),
            "resource_id": str(attrs.get("resource-id", "")),
            "class_name": str(attrs.get("class", "")),
            "bounds": _parse_bounds(attrs.get("bounds")),
            "clickable": flag("clickable"),
            "enabled": flag("enabled"),
            "focused": flag("focused"),
            "scrollable": flag("scrollable"),
            "checkable": flag("checkable"),
            "checked": flag("checked"),
            "password": is_password,
        })
    if not elements:
        # A well-formed document with no nodes is an incomplete observation;
        # grounding must not proceed as if the screen were understood.
        raise PhoneCommandError(
            "accessibility hierarchy has no elements", "ui_hierarchy_invalid"
        )
    return elements


class PhoneTransport:
    """A bounded, serial-pinned ADB client for the authorized OPPO A9."""

    expected_model = "CPH1938"

    def __init__(
        self,
        *,
        adb_path: str,
        serial: str = PHONE_PINNED_SERIAL,
        scrcpy_path: str = "",
        command_timeout: float = 15.0,
        screenshot_timeout: float = 20.0,
        collector_timeout: float = 15.0,
        virtual_display_required: bool = True,
    ) -> None:
        if serial != PHONE_PINNED_SERIAL:
            raise ValueError(f"phone serial is pinned to {PHONE_PINNED_SERIAL}")
        self.serial = serial
        self.adb_path = Path(adb_path)
        self.scrcpy_path = Path(scrcpy_path) if scrcpy_path else None
        self.command_timeout = max(1.0, float(command_timeout))
        self.screenshot_timeout = max(1.0, float(screenshot_timeout))
        self.collector_timeout = max(1.0, min(float(collector_timeout), 30.0))
        self.virtual_display_required = bool(virtual_display_required)
        self._processes: set[subprocess.Popen[bytes]] = set()
        self._process_lock = threading.RLock()
        self._closed = False
        self._last_state: dict[str, Any] = {}
        # Phase 3D-C collector intake. Payloads are validated before they enter
        # this bounded, in-memory queue; no ADB command or second transport is
        # involved. Conflicting metadata is rejected rather than queued.
        self._collector_lock = threading.RLock()
        self._collector_payloads: deque[ValidatedCollectorPayload] = deque()
        self._collector_dropped = 0

    # -- collector intake -------------------------------------------------

    def submit_collector_payload(
        self,
        raw: str | bytes | dict[str, Any],
        *,
        expected_correlation_id: str | None = None,
        expected_display_id: int | None = None,
    ) -> ValidatedCollectorPayload:
        """Validate and enqueue one collector payload without touching ADB.

        Callers that already minted a correlation id or discovered the hidden
        display must pass both, so a payload for a different observation or
        display can never enter the queue. Closed transports reject intake.
        """
        if self._closed:
            raise PhoneDisconnected("phone transport is closed")
        validated = validate_payload(
            raw,
            expected_correlation_id=expected_correlation_id,
            expected_display_id=expected_display_id,
        )
        if validated.rejection_category == ASSOCIATION_CONFLICT:
            # A display/window association conflict is never diagnostic-only
            # evidence: admitting it would let a wrong window look observable.
            raise DisplayCollectorError(ASSOCIATION_CONFLICT)
        with self._collector_lock:
            if len(self._collector_payloads) >= _MAX_QUEUED_COLLECTOR_PAYLOADS:
                self._collector_dropped += 1
                raise CollectorQueueFull("collector payload queue is full")
            self._collector_payloads.append(validated)
        return validated

    def take_collector_payload(self) -> ValidatedCollectorPayload | None:
        """Take the oldest validated payload, or None when no collector exists."""
        with self._collector_lock:
            if not self._collector_payloads:
                return None
            return self._collector_payloads.popleft()

    def _collector_queue_full(self) -> bool:
        with self._collector_lock:
            return len(self._collector_payloads) >= _MAX_QUEUED_COLLECTOR_PAYLOADS

    def health_snapshot(self) -> dict[str, Any]:
        """Read-only resource counters; no ADB command or probe is performed."""
        with self._process_lock:
            active_processes = len(self._processes)
        with self._collector_lock:
            queued = len(self._collector_payloads)
            dropped = self._collector_dropped
        return {
            "serial": self.serial,
            "closed": self._closed,
            "active_processes": active_processes,
            "queued_collector_payloads": queued,
            "max_queued_collector_payloads": _MAX_QUEUED_COLLECTOR_PAYLOADS,
            "dropped_collector_payloads": dropped,
        }

    def capture_collector_snapshot(
        self, correlation_id: str | None = None
    ) -> dict[str, Any]:
        """Run one approved collector invocation and intake its bounded payload.

        This is a source-only ADB-mediated bridge: the same pinned transport,
        fixed argv, existing display discovery and existing validated intake are
        reused. It returns only a small status projection; raw stdout, stderr,
        accessibility text and payload content are never returned or logged.
        """
        if self._collector_queue_full():
            raise CollectorQueueFull("collector payload queue is full")
        observation_id = _collector_correlation(correlation_id or new_id("obs_"))

        # require_display() performs the pinned preflight and discovers the
        # positive virtual display at call time. It is the same seam every other
        # observation uses; no display id is cached or defaulted.
        display_id = self.require_display()

        raw = self._adb_bytes(
            "exec-out", "am", "instrument", "-w",
            "-e", "correlation_id", observation_id,
            "-e", "display_id", str(display_id),
            "-e", "class", _COLLECTOR_TEST_CLASS,
            _COLLECTOR_RUNNER,
            timeout=self.collector_timeout,
        )
        if len(raw) > _MAX_COLLECTOR_OUTPUT_BYTES:
            raise DisplayCollectorError(PAYLOAD_TOO_LARGE)

        body = _extract_collector_json(raw)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DisplayCollectorError(MALFORMED_PAYLOAD) from exc
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise DisplayCollectorError(MALFORMED_PAYLOAD) from exc
        if not isinstance(payload, dict):
            raise DisplayCollectorError(MALFORMED_PAYLOAD)

        _assert_no_credential_fields(payload)
        validated = self.submit_collector_payload(
            payload,
            expected_correlation_id=observation_id,
            expected_display_id=display_id,
        )
        return {
            "ok": True,
            "correlation_id": validated.correlation_id,
            "display_id": validated.display_id,
            "actionable": validated.actionable,
        }

    # -- process plumbing ------------------------------------------------

    def _argv(self, *args: object) -> list[str]:
        return [str(self.adb_path), "-s", self.serial, *(str(a) for a in args)]

    def _raise_for_stderr(self, args: tuple[object, ...], stderr: str) -> None:
        lowered = stderr.casefold()
        # Instrumentation-specific failures get their own fixed categories.
        # The text is never echoed; only the category reaches an event or log.
        if "instrumentation_status_code: -1" in lowered or "instrumentation crashed" in lowered:
            raise CollectorCrashed("collector instrumentation failed")
        if any(
            marker in lowered
            for marker in (
                "no instrumentation", "instrumentation not found",
                "could not find instrumentation", "unknown class",
            )
        ):
            raise CollectorUnavailable("collector instrumentation is unavailable")
        if "unauthor" in lowered:
            raise PhoneUnauthorized(
                "device is not authorized for ADB; approve the PC fingerprint on the phone"
            )
        if any(word in lowered for word in ("offline", "device not found", "no devices", "connection")):
            raise PhoneDisconnected("authorized phone is offline or disconnected")
        raise PhoneCommandError(f"ADB {args[0] if args else 'command'} failed", "adb_error")

    def _run(self, *args: object, timeout: float | None = None) -> bytes:
        if self._closed:
            raise PhoneDisconnected("phone transport is closed")
        if not self.adb_path.is_file():
            raise PhoneAdbMissing(f"adb executable not found: {self.adb_path}")

        proc: subprocess.Popen[bytes] | None = None
        limit = self.command_timeout if timeout is None else max(1.0, float(timeout))
        try:
            proc = subprocess.Popen(
                self._argv(*args),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
            )
            with self._process_lock:
                self._processes.add(proc)
            out, err = proc.communicate(timeout=limit)
        except FileNotFoundError as exc:
            raise PhoneAdbMissing(f"adb executable not found: {self.adb_path}") from exc
        except subprocess.TimeoutExpired as exc:
            if proc is not None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.communicate(timeout=5)
                except Exception:  # noqa: BLE001 - cleanup must not mask timeout
                    pass
            raise PhoneTimeout(f"ADB {args[0] if args else 'command'} timed out") from exc
        finally:
            if proc is not None:
                with self._process_lock:
                    self._processes.discard(proc)

        if proc.returncode != 0:
            self._raise_for_stderr(args, err.decode("utf-8", "replace"))
        return out

    def _adb_text(self, *args: object, timeout: float | None = None) -> str:
        return self._run(*args, timeout=timeout).decode("utf-8", "replace").strip()

    def _adb_bytes(self, *args: object, timeout: float | None = None) -> bytes:
        return self._run(*args, timeout=timeout)

    def _close_processes(self) -> None:
        with self._process_lock:
            procs = list(self._processes)
            self._processes.clear()
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                pass

    # -- verification ----------------------------------------------------

    def verify_device(self) -> dict[str, Any]:
        """Verify serial, authorization and model before any other operation."""
        state = self._adb_text("get-state")
        lowered = state.casefold()
        if "unauthor" in lowered:
            raise PhoneUnauthorized("device is not authorized for ADB")
        if state != "device":
            raise PhoneDisconnected(f"authorized phone is '{state}', not 'device'")

        serial = self._adb_text("get-serialno")
        if serial != self.serial:
            raise PhoneSerialMismatch("ADB returned a serial other than the pinned device")

        model = self._adb_text("shell", "getprop", "ro.product.model")
        if model != self.expected_model:
            raise PhoneCommandError(
                f"unexpected phone model: expected {self.expected_model}",
                "device_mismatch",
            )

        self._last_state = {
            "serial": self.serial,
            "model": model,
            "state": "device",
            "authorized": True,
        }
        return dict(self._last_state)

    def _ensure_connected(self) -> dict[str, Any]:
        return self.verify_device()

    # -- display discovery -----------------------------------------------

    def _parse_display(self, dump: str) -> PhoneDisplay:
        # The gate script uses the same authoritative line. Never match display
        # 0 and never guess a number from a previous run.
        pattern = re.compile(
            r'DisplayInfo\{"scrcpy",\s*displayId\s+(\d+)', re.IGNORECASE
        )
        ids = {int(match) for match in pattern.findall(dump)}
        ids.discard(0)
        if len(ids) > 1:
            raise PhoneDisplayNotFound(
                "multiple scrcpy virtual displays found; refusing to guess",
                "display_ambiguous",
            )
        if not ids:
            raise PhoneDisplayNotFound(
                "scrcpy hidden display is not present; run the phone gate",
                "display_missing",
            )
        return PhoneDisplay(id=ids.pop(), name="scrcpy")

    def discover_display(self) -> PhoneDisplay:
        """Find the scrcpy display ID at call time; never reuse a fixed ID."""
        self._ensure_connected()
        dump = self._adb_text("shell", "dumpsys", "display")
        return self._parse_display(dump)

    def require_display(self) -> int:
        """Return the current hidden display ID or fail closed."""
        if not self.virtual_display_required:
            raise PhoneDisplayNotFound(
                "phone transport requires a virtual display", "display_missing"
            )
        return self.discover_display().id

    # -- observation -----------------------------------------------------

    def devices(self) -> dict[str, Any]:
        state = self.verify_device()
        return {
            "devices": [state],
            "serial": self.serial,
            "count": 1,
        }

    def state(self, correlation_id: str | None = None) -> dict[str, Any]:
        status = self.verify_device()
        display = self._parse_display(self._adb_text("shell", "dumpsys", "display"))
        captured_at, observation_id = _observation_stamp(correlation_id)
        return {
            **status,
            "hidden_display": display.id,
            "hidden_display_name": display.name,
            "display_id": display.id,
            "virtual_display_required": self.virtual_display_required,
            "captured_at": captured_at,
            "correlation_id": observation_id,
        }

    def screenshot(
        self, path: str | None = None, correlation_id: str | None = None
    ) -> dict[str, Any]:
        display = self.require_display()
        captured_at, observation_id = _observation_stamp(correlation_id)
        # `adb shell` allocates a PTY on the device and translates \n to \r\n,
        # which corrupts the PNG stream on Windows. `exec-out` is raw binary.
        raw = self._adb_bytes(
            "exec-out", "screencap", "-p", "-d", str(display),
            timeout=self.screenshot_timeout,
        )
        # Parse dimensions from the captured PNG itself; never guess or use a
        # hardcoded value. A malformed image fails closed here.
        width, height = _png_dimensions(raw)

        target = (
            Path(path)
            if path
            else DATA_DIR / "phone" / "screenshots" / (
                f"phone-{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}.png"
            )
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return {
            "path": str(target),
            "display_id": display,
            "bytes": len(raw),
            "format": "png",
            "captured_at": captured_at,
            "correlation_id": observation_id,
            "width": width,
            "height": height,
        }

    def ui_tree(self, correlation_id: str | None = None) -> dict[str, Any]:
        display = self.require_display()
        captured_at, observation_id = _observation_stamp(correlation_id)
        dump = self._adb_text("shell", "dumpsys", "window", "windows")
        windows: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None

        def finish() -> None:
            if current is not None:
                windows.append(current)

        for line in dump.splitlines():
            if "Window #" in line and "Window{" in line:
                finish()
                match = re.search(r"Window\{([^}]*)\}", line)
                current = {
                    "title": f"Window{{{match.group(1)}}}" if match else line.strip(),
                    "display_id": None,
                    "attrs": "",
                }
                continue
            if current is None:
                continue
            match = re.search(r"mDisplayId=(\d+)", line)
            if match:
                current["display_id"] = int(match.group(1))
            elif "mAttrs=" in line:
                current["attrs"] = line.split("mAttrs=", 1)[1].strip()[:300]

        finish()
        hidden = [w for w in windows if w["display_id"] == display]
        return {
            "kind": "window_tree",
            "display_id": display,
            "windows": hidden[:50],
            "count": len(hidden),
            "captured_at": captured_at,
            "correlation_id": observation_id,
        }

    def ui_hierarchy(self, correlation_id: str | None = None) -> dict[str, Any]:
        """Capture a bounded accessibility hierarchy from the pinned device.

        Every argv element is a fixed constant: no caller argument reaches the
        ADB command. The device-side XML file is written to a dedicated path
        and removed in ``finally`` even when the dump fails.

        Display association caveat: Android 11's ``uiautomator dump`` cannot
        target a non-default display. The discovered hidden display ID is
        returned for Phase 3B correlation, but the command cannot prove which
        display the dump came from. ``display_association`` records that limit
        honestly; downstream grounding must not claim more than the evidence.
        """
        display = self.require_display()
        captured_at, observation_id = _observation_stamp(correlation_id)
        device_path = "/sdcard/alan_grounding_ui.xml"
        raw = b""
        try:
            self._adb_text(
                "shell", "uiautomator", "dump", device_path,
                timeout=self.command_timeout,
            )
            raw = self._adb_bytes(
                "shell", "cat", device_path, timeout=self.command_timeout
            )
        finally:
            try:
                self._adb_text(
                    "shell", "rm", "-f", device_path, timeout=self.command_timeout
                )
            except PhoneError:
                # Cleanup must never mask the real observation result.
                pass
        elements = _parse_ui_hierarchy(raw)
        return {
            "kind": "accessibility_tree",
            "display_id": display,
            "display_association": "unverified_by_command",
            "elements": elements,
            "count": len(elements),
            "captured_at": captured_at,
            "correlation_id": observation_id,
        }

    # -- input ------------------------------------------------------------

    def _input(self, *command: object) -> dict[str, Any]:
        display = self.require_display()
        self._adb_text("shell", "input", "-d", str(display), *command)
        return {"ok": True, "display_id": display}

    def tap(self, x: int, y: int) -> dict[str, Any]:
        x = _as_int(x, "x", low=0, high=10000)
        y = _as_int(y, "y", low=0, high=10000)
        return self._input("tap", str(x), str(y))

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300
    ) -> dict[str, Any]:
        x1 = _as_int(x1, "x1", low=0, high=10000)
        y1 = _as_int(y1, "y1", low=0, high=10000)
        x2 = _as_int(x2, "x2", low=0, high=10000)
        y2 = _as_int(y2, "y2", low=0, high=10000)
        duration_ms = _as_int(duration_ms, "duration_ms", low=0, high=10000)
        return self._input("swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def text(self, text: str) -> dict[str, Any]:
        escaped = validate_text(text)
        return self._input("text", escaped)

    def key(self, name: str) -> dict[str, Any]:
        keycode = validate_key(name)
        return self._input("keyevent", keycode)

    def home(self) -> dict[str, Any]:
        return self._input("keyevent", "KEYCODE_HOME")

    def back(self) -> dict[str, Any]:
        return self._input("keyevent", "KEYCODE_BACK")

    def open_app(self, package: str) -> dict[str, Any]:
        pkg = validate_package(package)
        resolved = self._adb_text(
            "shell", "cmd", "package", "resolve-activity", "--brief", pkg
        )
        # Android 11 prepends a `priority=... preferredOrder=...` metadata line
        # before the component, so scan every line instead of assuming the
        # first one is the activity. Only a component belonging to the exact
        # validated package is accepted -- never a redirected launch target.
        component = ""
        component_re = re.compile(rf"^{re.escape(pkg)}/[A-Za-z0-9_.$]+$")
        for line in resolved.splitlines():
            candidate = line.strip()
            if component_re.fullmatch(candidate):
                component = candidate
                break
        if not component:
            raise PhoneCommandError("package has no launchable activity", "app_not_found")

        # The device shell (not the Windows one) parses this argument. An inner
        # class such as Shell$HomeActivity loses everything after `$` unless the
        # component is single-quoted. The strict regex above makes quoting safe:
        # no quote, semicolon, space or other metacharacter can reach the shell.
        display = self.require_display()
        self._adb_text(
            "shell", "am", "start", "--display", str(display),
            "-n", f"'{component}'",
        )
        return {"ok": True, "package": pkg, "display_id": display}

    # -- lifecycle --------------------------------------------------------

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._close_processes()
