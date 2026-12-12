"""Local HTTP server serving the neon UI and a chat API for Alan."""
from __future__ import annotations

import json
import logging
import hmac
import os
import re
import secrets
import inspect
import subprocess
import threading
import time
import uuid
from datetime import datetime

try:
    from dotenv import load_dotenv
    from pathlib import Path
    load_dotenv(Path(__file__).resolve().parents[3] / "config" / ".env", override=False)
except Exception:
    pass

logger = logging.getLogger("alan.desktop.neon")

try:
    from alan.interfaces.types import MemoryItem, MemoryLevel
except Exception:
    MemoryItem = None
    MemoryLevel = None

try:
    from alan.vision.engine import DEFAULT_ANALYSIS_PROMPT
except Exception:
    DEFAULT_ANALYSIS_PROMPT = "What do you see? Reply in one short sentence."

# agent-vision-toolkit
try:
    import sys as _sys
    _sys.path.insert(0, r"C:\work\agent-vision-toolkit")
    from vision_client import describe_image, image_path_to_data_url, load_default_env
    load_default_env()
    VISION_AVAILABLE = True
except Exception as _e:
    VISION_AVAILABLE = False
    describe_image = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import urllib.request
from urllib.parse import urlparse
from .credentials import (
    configure_provider_from_message,
    looks_like_api_key,
    provider_setup_requested,
)
from .. import provider_setup
from ..config import HOME, SETTINGS_FILE, load_settings
from ..interfaces.types import redact, tools_disallowed

RESOURCES = Path(__file__).parent / "resources" / "neon"
PORT = 8767
#: Bound the wait for a sidecar started by the first mic click. A model load
#: can be slow, but the UI must never hang on a sidecar that never answers.
VOICE_START_TIMEOUT = 20.0
#: Neon-only capture limits. settings.toml keeps the CLI/engine timings.
VOICE_NO_SPEECH_SECONDS = 10.0
VOICE_MAX_SECONDS = 30.0
#: Message shown when a stuck transcript is kept out of the chat pipeline.
SUSPECT_TRANSCRIPT_MESSAGE = "That sounded like background noise, try again"
#: An empty transcript near full scale is distortion/clipping, not "silence".
VOICE_FULL_SCALE_PEAK = 32000
#: The device list is a tiny stdlib+PyAudio subprocess, never a resident sidecar.
VOICE_DEVICES_TIMEOUT = 10.0
#: Per-device level check: three seconds of reading, generous wall-clock cap
#: for a slow driver open plus a possible native-format retry.
VOICE_TEST_DEVICE_SECONDS = 3.0
VOICE_TEST_DEVICE_TIMEOUT = 20.0
#: A Test result only qualifies a device for Use for this long (15 minutes).
VOICE_TEST_FRESH_SECONDS = 900.0
VOICE_TEST_DEVICE_INDEX_MAX = 10000
#: Duplicated from src/whisper_recorder.py (stdlib-only there, deliberately not
#: imported into the desktop process). Used only for timing sanity checks.
VOICE_RECORDER_SAMPLE_RATE = 16000
VOICE_RECORDER_CHUNK_SIZE = 1024
#: Error text that means a driver/driver-owner contention, not a bad verdict.
_VOICE_DEVICE_UNAVAILABLE_RE = re.compile(
    r"device unavailable|unavailable|invalid device|in use|busy|"
    r"could not open|cannot open|no microphone",
    re.IGNORECASE,
)
NOTIFY_CALLBACK = None
#: Coordination lock protecting the shared Alan runtime lifecycle. All
#: Alan-dependent HTTP endpoints must hold this lock for their complete
#: request lifecycle. This serializes Alan operations in Phase 1 while
#: conversation state remains on a single shared instance.
_alan_lock = threading.RLock()
#: Serializes microphone capture sessions so only one /api/voice/listen
#: request can open the mic at a time. Held only around the mic state
#: check and the blocking listen() call, never across unrelated Alan
#: operations.
_mic_lock = threading.Lock()
#: Speech output shared with the handler. Set by AlanNeonWindow.
speech_output = None
#: Voice sidecar lifecycle holder. Set by AlanNeonWindow to an object exposing
#: ``start_voice_sidecar() -> bool`` so the listen endpoint can lazily start
#: the whisper-flow sidecar on first mic use (keeps the machine cool when idle).
voice_sidecar = None
#: Audio coordinator shared with AlanNeonWindow. Serializes mic capture and
#: TTS playback so they never overlap. Set by AlanNeonWindow.
audio_coordinator = None
#: Audio engine shared with AlanNeonWindow. Owns physical audio devices in
#: the main process. Set by AlanNeonWindow.
audio_engine = None
#: Mutable so the listen handler can set it without a ``global`` statement.
#: Exposed on /api/voice/status only as a fact: capture has started. It does
#: not claim the sidecar is ready or that a transcript exists.
voice_state = {"capturing": False}
#: Hand-off between POST /api/voice/listen and POST /api/voice/stop. ``path``
#: is a private JSON file polled by the recorder; ``mode`` survives a Stop
#: clicked before the capture subprocess exists.
_voice_control = {"path": "", "mode": "", "active": False}
_voice_control_lock = threading.Lock()
#: Always-listening manager. Constructed by AlanNeonWindow after the shared
#: speech/audio objects exist; the HTTP layer only owns its lifecycle.
hands_free = None
#: Last recorder mic-level report, exposed on /api/voice/diagnostics so the
#: panel can show the final level after an attempt. Updated only from the
#: listen response; this never opens audio or starts a sidecar.
_voice_last_level: dict | None = None
#: Snapshot of the last successful explicit /api/voice/devices click. Used by
#: /api/voice/use-device so it can never silently pick an unverified index.
_voice_listed_devices: list[dict] = []
_voice_listed_lock = threading.Lock()
#: Last /api/voice/test-device outcome per index, for this server process only.
#: /api/voice/use-device refuses an index that has no recent qualifying test.
_voice_last_tests: dict[int, dict] = {}
_voice_last_tests_lock = threading.Lock()


def _send_json(handler, payload, status: int = 200) -> None:
    """Send one JSON body. Shared by the voice branches touched by mic fix."""
    out = json.dumps(payload, default=str).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(out)))
    handler.end_headers()
    handler.wfile.write(out)


#: Largest request body accepted. The vision endpoint posts base64 images, so
#: this is generous -- but bounded, because an unauthenticated socket could
#: otherwise ask the server to allocate memory from Content-Length alone.
MAX_REQUEST_BODY = 25 * 1024 * 1024

#: Names that mean "this machine". A request whose Host is anything else is a
#: DNS-rebinding attempt: the packet still arrives on loopback, but the page
#: that sent it believes it is talking to its own origin.
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})

#: Header carrying the per-launch token. The served page learns it from the
#: bootstrap script; a request without it can still read static files but not
#: touch /api/*. Empty token means token enforcement is off (tests build the
#: handler directly); start_server always sets one.
TOKEN_HEADER = "X-Alan-Token"


def _host_name(header_value: str) -> str:
    """The host part of a Host header, with the port and IPv6 brackets removed."""
    value = (header_value or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end != -1 else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _loopback_host(header_value: str) -> bool:
    return _host_name(header_value) in _LOOPBACK_NAMES


def _origin_matches(origin: str, host_header: str, port: int) -> bool:
    """Whether an Origin header names this server, not a page that reached it.

    A cross-origin page can POST here without reading the reply; rejecting a
    foreign Origin is what stops that page from driving the assistant through a
    simple request.
    """
    from urllib.parse import urlsplit

    if not origin or origin == "null":
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return False
    if (parsed.hostname or "").lower() not in _LOOPBACK_NAMES:
        return False
    try:
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    if origin_port != port:
        return False
    # When the browser sends both, they must agree. A mismatch is the
    # signature of a request assembled by something other than the page.
    if host_header and _host_name(host_header) not in _LOOPBACK_NAMES:
        return False
    return True


#: Injected into the served page before any app script runs. It attaches the
#: per-launch token to same-origin /api/ fetches so the UI keeps working while
#: an arbitrary local process cannot drive those endpoints.
_TOKEN_BOOTSTRAP = """<script>
(function(){
  window.__ALAN_TOKEN__ = %s;
  var _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function(input, init){
      try {
        var url = (typeof input === "string") ? input : (input && input.url) || "";
        var isApi = url.indexOf("/api/") === 0 ||
          url.indexOf(location.origin + "/api/") === 0;
        if (isApi && window.__ALAN_TOKEN__) {
          init = init || {};
          var headers = new Headers(init.headers || {});
          if (!headers.has("X-Alan-Token")) {
            headers.set("X-Alan-Token", window.__ALAN_TOKEN__);
          }
          init.headers = headers;
        }
      } catch (e) {}
      return _fetch.call(this, input, init);
    };
  }
})();
</script>
"""


#: Recorder lines worth promoting to the plain-language error. Live partials
#: are bare indented lines and are deliberately not included here.
_VOICE_REASON_PREFIXES = (
    "no microphone:",
    "whisper sidecar unreachable:",
    "the sidecar speaks protocol",
    "model ",
    "websocket-client is not installed",
    "cannot open ",
    "aborted.",
    "sidecar connection dropped:",
    "heard nothing:",
)


def _voice_reason(detail: str) -> str:
    """Pick the recorder's actual explanation, not its startup chatter."""
    lines = [line.strip() for line in (detail or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith(_VOICE_REASON_PREFIXES):
            return line
    return lines[-1] if lines else "no diagnostic output"


def _voice_below_threshold_hint(settings, level=None) -> str:
    """Explain a clean recording that never crossed the speech threshold."""
    try:
        peak = int((level or {}).get("peak", 0))
    except (AttributeError, TypeError, ValueError):
        peak = 0
    return (
        "Heard nothing above the noise threshold - the microphone may be "
        "muted, too quiet, or not the one you are speaking into "
        f"(loudest {peak}, device {settings.device}, "
        f"threshold {settings.threshold})"
    )


def _voice_empty_hint(settings, level, below_threshold: bool = False) -> str:
    """Pick the honest explanation for an empty transcript.

    A full-scale recording is not "below threshold"; neither is ordinary sound
    that simply failed to transcribe. Only zero speech frames (or the
    recorder's explicit silence report) gets the old warning.
    """
    level = level if isinstance(level, dict) else {}
    try:
        peak = int(level.get("peak", 0))
    except (TypeError, ValueError):
        peak = 0
    try:
        speech_frames = int(level.get("speech_frames", 0))
    except (TypeError, ValueError):
        speech_frames = 0
    if peak >= VOICE_FULL_SCALE_PEAK:
        return (
            f"The microphone signal is at full scale (loudest {peak}). "
            "The input may be distorted or the wrong device is selected - "
            "open Voice diagnostics and click List microphones."
        )
    if below_threshold or speech_frames == 0:
        return _voice_below_threshold_hint(settings, level)
    return (
        f"Sound was detected (loudest {peak}) but no words were recognised - "
        "try speaking closer and a little louder."
    )


def _voice_level_payload(settings) -> dict:
    """Settings-based fallback for listen responses with no recorder output."""
    try:
        device = int(getattr(settings, "device", -1))
    except (TypeError, ValueError):
        device = -1
    try:
        threshold = int(getattr(settings, "threshold", 0))
    except (TypeError, ValueError):
        threshold = 0
    return {
        "peak": 0,
        "threshold": threshold,
        "speech_frames": 0,
        "frames": 0,
        "device": device,
        "rms": 0,
        "dc": 0,
        "clipped_frames": 0,
    }


def _voice_level_from_details(detailed, settings) -> dict:
    """Prefer the recorder's parsed level line; keep the shape on every path."""
    result = _voice_level_payload(settings)
    level = detailed.get("level") if isinstance(detailed, dict) else None
    if isinstance(level, dict):
        for key in ("peak", "threshold", "speech_frames", "frames", "device",
                    "rms", "dc", "clipped_frames"):
            try:
                result[key] = int(level[key])
            except (KeyError, TypeError, ValueError):
                pass
    # The recorder prints "rate=<Hz>" on its listening line. Surface a mismatch
    # in Show details instead of leaving the user to spot it in the raw tail.
    detail_text = " ".join(
        str(detailed.get(key) or "")
        for key in ("detail", "log_detail")
    ) if isinstance(detailed, dict) else ""
    match = re.search(r"\brate=(\d+)", detail_text)
    if match:
        rate = int(match.group(1))
        result["rate"] = rate
        # Only add the extra keys when the recorder actually reported a rate:
        # older listeners compare the level dict exactly.
        result["rate_warning"] = (
            "" if rate == VOICE_RECORDER_SAMPLE_RATE else
            f"Stream rate {rate} Hz; Alan records at 16 kHz "
            f"({VOICE_RECORDER_SAMPLE_RATE} Hz) mono."
        )
    return result


def _voice_devices_payload() -> dict:
    """Enumerate input devices in a short, opt-in subprocess.

    This never imports PyAudio in the desktop process and never opens or reads
    an audio stream. It only runs when the user clicks List microphones, and a
    live listen request is refused so two processes never contend for the mic.
    """
    global _voice_listed_devices
    with _voice_control_lock:
        listen_active = bool(_voice_control.get("active"))
    if listen_active or bool(voice_state.get("capturing")):
        return {
            "ok": False,
            "message": (
                "A recording is in progress. Finish or cancel it before "
                "listing microphones."
            ),
        }

    python = HOME / "env" / "whisper" / "python" / "python.exe"
    script = HOME / "src" / "list_audio_devices.py"
    if not python.is_file() or not script.is_file():
        return {
            "ok": False,
            "error": (
                "Device listing is unavailable: the whisper interpreter or "
                "src\\list_audio_devices.py is missing."
            ),
        }

    try:
        completed = subprocess.run(
            [str(python), str(script)],
            capture_output=True,
            text=True,
            timeout=VOICE_DEVICES_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": (
                f"Listing microphones timed out after "
                f"{int(VOICE_DEVICES_TIMEOUT)} seconds."
            ),
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": f"Could not list microphones: {redact(str(exc))}",
        }

    if completed.returncode != 0:
        reason = redact((completed.stderr or completed.stdout or "").strip())[-500:]
        return {
            "ok": False,
            "error": (
                f"Microphone listing failed (exit {completed.returncode}): "
                f"{reason or 'no diagnostic output'}"
            ),
        }
    try:
        payload = json.loads(completed.stdout or "")
    except (TypeError, ValueError):
        return {"ok": False, "error": "Microphone listing returned invalid JSON."}
    if not isinstance(payload, dict) or payload.get("ok") is False:
        raw_reason = (
            payload.get("error", "unknown error")
            if isinstance(payload, dict) else "unknown error"
        )
        return {
            "ok": False,
            "error": f"Microphone listing failed: {redact(str(raw_reason))}",
        }

    devices = payload.get("devices")
    if not isinstance(devices, list):
        return {"ok": False, "error": "Microphone listing returned no device list."}
    with _voice_listed_lock:
        _voice_listed_devices = [
            dict(item) for item in devices if isinstance(item, dict)
        ]
    try:
        configured = int(load_settings().voice.device)
    except (AttributeError, TypeError, ValueError):
        configured = -1
    return {
        "ok": True,
        "devices": devices,
        "configured_device": configured,
        "default_input": payload.get("default_input"),
        "message": "Copy this device list back after the mic test.",
    }


def _valid_voice_device_index(value) -> tuple[bool, int | None]:
    """JSON integers only; bool is not an index and huge values are rejected."""
    if isinstance(value, bool) or not isinstance(value, int):
        return False, None
    if value < 0 or value > VOICE_TEST_DEVICE_INDEX_MAX:
        return False, None
    return True, value


def _voice_cached_input_devices() -> list[tuple[int, dict]]:
    """Read-only copy of the last explicit List microphones result."""
    with _voice_listed_lock:
        devices = [dict(item) for item in _voice_listed_devices if isinstance(item, dict)]
    inputs = []
    for item in devices:
        try:
            index = int(item.get("index"))
            channels = int(item.get("maxInputChannels", 0) or 0)
        except (TypeError, ValueError):
            continue
        if channels > 0:
            inputs.append((index, item))
    return inputs


def _voice_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _voice_timing_verdict(result: dict) -> str:
    """Refuse readings whose buffer count or wall clock cannot be a live mic."""
    try:
        elapsed = float(result.get("elapsed_seconds") or 0.0)
        expected = float(result.get("expected_frames") or 0.0)
        requested = float(result.get("seconds") or VOICE_TEST_DEVICE_SECONDS)
    except (TypeError, ValueError):
        return ""
    if elapsed <= 0 or expected <= 0 or requested <= 0:
        return ""  # older payloads have no timing facts: nothing to judge
    frames = max(0, _voice_int(result.get("frames")))
    abnormal = (
        frames > 2 * expected
        or frames < 0.5 * expected
        or elapsed > 2 * requested
        or elapsed < 0.5 * requested
    )
    if not abnormal:
        return ""
    return (
        f"Stream timing abnormal: {frames} buffers in {elapsed:g}s "
        f"(expected about {expected:g}). The audio may not be a live microphone signal."
    )


def _voice_native_verdict(result: dict) -> str:
    """A native-format-only read is not usable by the 16 kHz mono recorder."""
    if str(result.get("mode") or "") != "native":
        return ""
    opened = result.get("opened") if isinstance(result.get("opened"), dict) else {}
    rate = _voice_int(opened.get("rate"))
    channels = _voice_int(opened.get("channels"))
    return (
        "Not usable for Alan: this entry only opens at its own format "
        f"({rate} Hz, {channels} ch), but the recorder needs 16 kHz mono."
    )


def _voice_opens_16k_mono(result: dict) -> bool:
    """True only for the requested-format read, not a native fallback."""
    if str(result.get("mode") or "") != "requested16k":
        return False
    opened = result.get("opened") if isinstance(result.get("opened"), dict) else {}
    return (
        _voice_int(opened.get("rate")) == VOICE_RECORDER_SAMPLE_RATE
        and _voice_int(opened.get("channels")) == 1
    )


def _voice_test_verdict(result: dict) -> str:
    """One exact plain-language verdict for a successful level measurement."""
    timing = _voice_timing_verdict(result)
    if timing:
        return timing
    native = _voice_native_verdict(result)
    if native:
        return native
    rms = _voice_int(result.get("rms"))
    peak = _voice_int(result.get("peak"))
    total_samples = max(0, _voice_int(result.get("total_samples")))
    clipped_samples = max(0, _voice_int(result.get("clipped_samples")))
    frames = max(0, _voice_int(result.get("frames")))
    clipped_frames = max(0, _voice_int(result.get("clipped_frames")))
    if total_samples > 0:
        saturated_clip = clipped_samples > total_samples * 0.02
    else:  # compatibility with older payloads that had only buffer counts
        saturated_clip = frames > 0 and clipped_frames > frames * 0.05
    if rms >= 12000 or saturated_clip:
        return (
            "Saturated: the signal is at or near full scale. Lower the Windows "
            "input volume/boost or try another entry for this microphone."
        )
    if rms < 30 and peak < 300:
        return "Nearly silent: the mic may be muted, too quiet, or this is the wrong entry."
    if not _voice_opens_16k_mono(result):
        return (
            "Not usable for Alan: only a 16 kHz mono stream can be recorded. "
            "Try another entry for this microphone."
        )
    return f"Looks usable (peak {peak}, average level {rms})."


def _voice_selected_test_result(payload: dict) -> dict:
    """Never promote a native retry: the recorder cannot use that format."""
    return payload if isinstance(payload, dict) else {}


def _voice_test_qualifies(result, verdict: str) -> bool:
    """Only a recent, successful, 16 kHz mono 'Looks usable' test unlocks Use."""
    if not isinstance(result, dict) or not result.get("ok"):
        return False
    return str(verdict).startswith("Looks usable") and _voice_opens_16k_mono(result)


def _voice_record_test(index: int, payload: dict) -> None:
    """Remember every completed test attempt, qualifying or not."""
    global _voice_last_tests
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        result = {}
    verdict = str(payload.get("verdict") or "")
    entry = {
        "at": time.monotonic(),
        "ok": bool(payload.get("ok")),
        "verdict": verdict,
        "qualifies": _voice_test_qualifies(result, verdict),
        "device": str(result.get("device") or ""),
    }
    with _voice_last_tests_lock:
        _voice_last_tests[index] = entry


def _voice_use_test_blocker(index: int) -> str:
    """Empty when this index has a fresh qualifying test; otherwise the reason."""
    with _voice_last_tests_lock:
        entry = dict(_voice_last_tests.get(index) or {})
    if not entry:
        return "Press Test for this microphone first; Use needs a passing test result."
    try:
        age = time.monotonic() - float(entry.get("at", 0.0))
    except (TypeError, ValueError):
        age = VOICE_TEST_FRESH_SECONDS + 1
    if age > VOICE_TEST_FRESH_SECONDS:
        return "That test is too old. Press Test for this microphone again."
    if not entry.get("qualifies"):
        return (
            "The latest test for this microphone did not pass: "
            + (str(entry.get("verdict") or "no usable result")[:160])
            + " Press Test again after fixing the input."
        )
    return ""


def _voice_stale_device_warning(index: int, listed_item: dict) -> str:
    """Warn only on a clean success when an index now names another device."""
    if not isinstance(listed_item, dict):
        return ""
    with _voice_last_tests_lock:
        entry = dict(_voice_last_tests.get(index) or {})
    tested = str(entry.get("device") or "").strip().casefold()
    listed = str(listed_item.get("name") or "").strip().casefold()
    if not tested or not listed or tested == listed:
        return ""
    tested_short = str(entry.get("device"))[:80]
    listed_short = str(listed_item.get("name"))[:80]
    return (
        f" Warning: index {index} tested as '{tested_short}' but is now listed "
        f"as '{listed_short}'. Press Test again before recording."
    )


def _voice_unavailable_hint(text: str) -> str:
    """Add an actionable suffix when a driver/device contention error appears."""
    if _VOICE_DEVICE_UNAVAILABLE_RE.search(str(text or "")):
        return (
            " The device may be unavailable or in use by another app; close "
            "other microphone apps or try another entry for it."
        )
    return ""


def _voice_test_result_payload(completed, index: int) -> dict:
    """Turn the child's single JSON line into a stable HTTP payload."""
    stdout = completed.stdout or ""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    parsed = None
    if lines:
        try:
            candidate = json.loads(lines[-1])
            if isinstance(candidate, dict):
                parsed = dict(candidate)
        except (TypeError, ValueError):
            pass
    if parsed is None:
        reason = redact(str(completed.stderr or stdout or "").strip())[-300:]
        verdict = (
            "Could not test this microphone: the test script returned no readable result. "
            + (reason or "(no diagnostic output)")
        )
        return {
            "ok": False,
            "index": index,
            "result": None,
            "verdict": verdict + _voice_unavailable_hint(verdict),
        }

    parsed.setdefault("index", index)
    if completed.returncode != 0 and parsed.get("ok"):
        parsed["ok"] = False
        raw_error = redact(str(completed.stderr or "").strip())[-300:]
        parsed["error"] = raw_error or f"test script exited {completed.returncode}"
    if parsed.get("ok"):
        verdict = _voice_test_verdict(_voice_selected_test_result(parsed))
    else:
        reason = redact(str(parsed.get("error") or "unknown error"))[-300:]
        verdict = "Could not test this microphone: " + reason
        verdict += _voice_unavailable_hint(verdict)
    return {
        "ok": bool(parsed.get("ok")),
        "index": index,
        "result": parsed,
        "verdict": verdict,
    }


def _voice_use_device_payload(index: int) -> dict:
    """Change only the [voice] device value, with a timestamped backup.

    This is the sole writer of config/settings.toml in the mic-test feature.
    Anything ambiguous (missing section, duplicate key, multiple sections,
    non-integer value) is refused before any file is written.
    """
    path = Path(SETTINGS_FILE)
    if not path.is_file():
        return {"ok": False, "error": "settings.toml is missing."}
    try:
        original = path.read_bytes()
        text = original.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        return {"ok": False, "error": f"Could not read settings.toml: {redact(str(exc))}"}

    lines = text.splitlines(keepends=True)
    voice_sections = 0
    in_voice = False
    device_matches = []
    for line_no, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            close = stripped.find("]")
            if close < 0:
                continue
            in_voice = stripped[1:close].strip() == "voice"
            if in_voice:
                voice_sections += 1
            continue
        if in_voice:
            match = re.match(
                r"^\s*device\s*=\s*(-?\d+)\s*(?:#.*)?$",
                line.rstrip("\r\n"),
            )
            if match:
                device_matches.append((line_no, match))

    if voice_sections != 1:
        return {"ok": False, "error": "settings.toml has no unambiguous [voice] section."}
    if len(device_matches) != 1:
        return {"ok": False, "error": "settings.toml has no unambiguous [voice] device key."}
    line_no, match = device_matches[0]
    old_value = int(match.group(1))
    line = lines[line_no]
    new_line = line[:match.start(1)] + str(index) + line[match.end(1):]
    updated = list(lines)
    updated[line_no] = new_line

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(path.name + ".bak-" + stamp)
    if backup.exists():
        return {"ok": False, "error": "A backup with this timestamp already exists; try again."}
    try:
        backup.write_bytes(original)
    except OSError as exc:
        return {"ok": False, "error": f"Could not back up settings.toml: {redact(str(exc))}"}

    def _restore() -> None:
        try:
            path.write_bytes(original)
        except OSError:
            pass

    try:
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.write("".join(updated))
        # Read back as bytes so Windows CRLF is compared exactly; universal
        # newline translation here would report a false mismatch.
        check = path.read_bytes().decode("utf-8").splitlines(keepends=True)
        if (
            len(check) != len(lines)
            or check[line_no] != new_line
            or any(check[i] != lines[i] for i in range(len(lines)) if i != line_no)
        ):
            _restore()
            return {"ok": False, "error": "settings.toml verification failed; original restored."}
    except (OSError, UnicodeError) as exc:
        _restore()
        return {"ok": False, "error": f"Could not update settings.toml: {redact(str(exc))}"}

    return {
        "ok": True,
        "device": index,
        "previous_device": old_value,
        "backup": str(backup),
        "message": (
            f"Device now {index}. The next recording uses it. Voice settings "
            "are re-read from config/settings.toml on each listen request."
        ),
    }


def _is_suspect_transcript(text: str) -> bool:
    """Pure guard for a stuck ASR loop; no I/O and no logging inside.

    Catches a sentence repeated three times, a short phrase that dominates the
    text, repeated single words, and runaway length. Normal speech with a few
    common repeated words is left alone.
    """
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    if len(cleaned) > 1000:
        return True
    if not cleaned:
        return False

    sentences = [
        re.sub(r"\s+", " ", sentence.strip().lower())
        for sentence in re.split(r"[.!?]+", cleaned)
        if sentence.strip()
    ]
    if any(sentences.count(sentence) >= 3 for sentence in set(sentences)):
        return True

    words = [
        re.sub(r"[^a-z0-9']", "", word.lower())
        for word in cleaned.split()
    ]
    words = [word for word in words if word]
    total = len(words)
    if not total:
        return False

    for size in range(1, min(6, total) + 1):
        counts: dict[str, int] = {}
        for index in range(total - size + 1):
            phrase = " ".join(words[index:index + size])
            counts[phrase] = counts.get(phrase, 0) + 1
        for count in counts.values():
            if count < 3:
                continue
            coverage = (count * size) / total
            if size == 1 and coverage >= 0.4:
                return True
            if size > 1 and coverage >= 0.35:
                return True
    return False


def _log_suspect_transcript(length: int) -> None:
    """Log the rejection with its length, never the rejected text."""
    logger.info("voice listen result=suspect transcript_len=%d", length)


def _voice_listen_begin() -> None:
    """Mark a listen request as live, even before capture actually starts."""
    with _voice_control_lock:
        _voice_control["active"] = True


def _voice_listen_end() -> None:
    """Clear the listen-request marker; Stop/Cancel no longer applies."""
    with _voice_control_lock:
        _voice_control["active"] = False


def _clear_voice_control() -> None:
    """Clear and remove the private Stop/Cancel hand-off file."""
    with _voice_control_lock:
        path = _voice_control["path"]
        _voice_control["path"] = ""
        _voice_control["mode"] = ""
        _voice_control["active"] = False
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def _log_voice_listen_outcome(
    result_type: str,
    settings,
    *,
    elapsed: float,
    exit_code="-",
    detail: str = "",
    transcript_len: int = 0,
) -> None:
    """One structured line per listen attempt. Never logs transcript text."""
    safe_detail = redact(str(detail or "")).replace("\n", " | ")[:1200] or "-"
    message = (
        "voice listen result=%s exit=%s elapsed=%.3fs device=%s threshold=%s "
        "transcript_len=%d detail=%s"
    )
    args = (
        result_type, exit_code, elapsed, settings.device, settings.threshold,
        transcript_len, safe_detail,
    )
    if result_type == "error":
        logger.warning(message, *args)
    else:
        logger.info(message, *args)


def _voice_diagnostics_payload() -> dict:
    """Read-only voice facts for the UI panel. Never opens audio or a sidecar."""
    settings = load_settings().voice
    payload = {
        "recorder_settings": {
            "device": settings.device,
            "threshold": settings.threshold,
            "silence_ms": settings.silence_ms,
            "model": settings.model,
        },
        "recorder_files": {"python": False, "script": False},
        "websocket_url": "",
        "sidecar": {"ok": False, "note": "not checked"},
        "sidecar_log": {"exists": False, "path": "", "lines": []},
        "last_level": dict(_voice_last_level) if _voice_last_level else None,
    }
    try:
        from .. import voice

        payload["websocket_url"] = voice.ws_url(settings)
        payload["recorder_files"] = {
            "python": voice.RECORDER_PY.is_file(),
            "script": voice.RECORDER.is_file(),
        }
        ok, note = voice.ready(settings)
        payload["sidecar"] = {"ok": bool(ok), "note": redact(str(note))}
    except Exception as e:
        payload["error"] = redact(f"{type(e).__name__}: {e}")
    try:
        log_path = HOME / "data" / "logs" / "whisper-sidecar.log"
        payload["sidecar_log"]["path"] = str(log_path)
        payload["sidecar_log"]["exists"] = log_path.is_file()
        if log_path.is_file():
            lines = [
                redact(line.strip()) for line in
                log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
            payload["sidecar_log"]["lines"] = lines[-20:]
    except Exception as e:
        payload["sidecar_log"]["error"] = redact(f"{type(e).__name__}: {e}")
    return payload


def _active_speech_output():
    """Return the adapter whose state the status endpoints should report.

    The window binds the same adapter to both the module global and the
    handler class attribute.  The module global is authoritative here because
    headless mic tests replace it to control the speaking guard; falling back
    to a stale class attribute would make those tests refuse every mic click.
    Chat enqueue itself uses ``NeonHandler.speech_output`` directly, so status
    must not invent a speaker from a test-only class-level mock.
    """
    return speech_output


def _speech_is_playing() -> bool:
    """Fail-closed speaking guard shared by mic and mic-test endpoints.

    ``None`` means no Neon speech adapter is installed (headless tests), so it
    is not treated as an active speaker.  A real adapter whose state cannot be
    read is treated as speaking: it is safer to refuse a mic click than to
    record Alan's own voice.
    """
    output = _active_speech_output()
    if output is None:
        return False
    try:
        return bool(output.is_playing())
    except Exception:
        return True


def _tts_status_payload() -> dict:
    """Truthful TTS state for the Neon UI, backed by the live adapter."""
    payload = {
        "ok": False,
        "enabled": False,
        "playable": False,
        "speaking": False,
        "busy": False,
        "queued": False,
        "audible": False,
        "tts_request_active": False,
        "tts_generating": False,
        "audio_queued": False,
        "audio_playback_active": False,
        "audio_playback_completed": False,
        "request_id": "",
        "note": "speech output unavailable",
        "last_error": "",
        "engine": "",
        "last_queue_wait_ms": 0.0,
        "last_speech_start_ms": 0.0,
        "sidecar_connected": False,
        "playback_active": False,
    }
    output = _active_speech_output()
    if output is None:
        return payload

    try:
        health = output.health_check() or {}
    except Exception as exc:  # noqa: BLE001 - status must never raise
        health = {"ok": False, "note": f"TTS status failed: {exc}"}
    payload.update({
        "ok": bool(health.get("ok")),
        "enabled": bool(health.get("enabled")),
        "playable": bool(health.get("playable")),
        "speaking": bool(health.get("audible") or health.get("speaking")),
        "busy": bool(health.get("in_progress") or health.get("queue_size", 0)),
        "queued": bool(health.get("queue_size", 0)),
        "audible": bool(health.get("audible")),
        "tts_request_active": bool(health.get("tts_request_active")),
        "tts_generating": bool(health.get("tts_generating")),
        "audio_queued": bool(health.get("audio_queued")),
        "audio_playback_active": bool(health.get("audio_playback_active")),
        "audio_playback_completed": bool(
            health.get("audio_playback_completed")
        ),
        "request_id": str(health.get("request_id") or ""),
        "note": redact(str(health.get("note") or "")),
        "last_error": redact(str(health.get("last_error") or "")),
        "engine": str(health.get("engine") or ""),
        "last_queue_wait_ms": round(
            max(0.0, float(health.get("last_queue_wait_ms") or 0.0)), 3
        ),
        "last_speech_start_ms": round(
            max(0.0, float(health.get("last_speech_start_ms") or 0.0)), 3
        ),
    })

    if audio_engine is not None:
        try:
            payload["sidecar_connected"] = bool(
                audio_engine.sidecar_connected()
            )
        except Exception:
            payload["sidecar_connected"] = False
        try:
            playback = audio_engine.get_playback_status() or {}
            payload["playback_active"] = bool(playback.get("playback_active"))
        except Exception:
            payload["playback_active"] = False
    return payload


def _voice_status_payload() -> dict:
    """Build /api/voice/status once for both GET and POST.

    ``ok`` is true only when the STT sidecar actually answered /ready.
    ``can_start`` is a separate lazy-start state: nothing is listening yet,
    but the window and the sidecar launcher are present, so a mic click may
    start it. The UI uses that bit to avoid a dead button without ever calling
    an unreachable sidecar "ready".
    """
    with _alan_lock:
        alan = NeonHandler.alan
    tts = _tts_status_payload()
    status = {
        "ok": False,
        "speaking": bool(tts["speaking"]),
        "can_start": False,
        "capturing": bool(voice_state["capturing"]),
        "error": "",
        "tts": tts,
        "tts_speaking": bool(tts["speaking"]),
        "tts_degraded": not tts["ok"],
    }
    if alan is None:
        status["error"] = "Alan not initialized"
        return status
    try:
        settings = load_settings().voice
        from ..voice import ready as _voice_ready

        reachable, note = _voice_ready(settings)
        status["ok"] = reachable
        status["note"] = note
        status["enabled"] = bool(settings.enabled)
        if (
            not reachable
            and settings.enabled
            and voice_sidecar is not None
            and "not reachable" in note
        ):
            status["can_start"] = True
    except Exception as e:
        status["error"] = redact(str(e))
    speaking = _speech_is_playing()
    status["speaking"] = speaking
    status["tts_speaking"] = speaking
    return status


def _handle_voice_test_device(handler, data: dict) -> None:
    """POST /api/voice/test-device: guarded, bounded, read-only mic test."""
    valid, index = _valid_voice_device_index(data.get("index"))
    if not valid:
        _send_json(handler, {
            "ok": False,
            "error": "index must be an integer between 0 and "
                     f"{VOICE_TEST_DEVICE_INDEX_MAX}",
        }, 400)
        return

    with _voice_control_lock:
        listen_active = bool(_voice_control.get("active"))
    if listen_active or bool(voice_state.get("capturing")):
        _send_json(handler, {
            "ok": False,
            "index": index,
            "message": "A recording is in progress. Finish or cancel it before testing a microphone.",
        }, 409)
        return

    speaking = _speech_is_playing()
    if speaking:
        _send_json(handler, {
            "ok": False,
            "index": index,
            "error": "Alan is speaking — wait before testing a microphone",
        }, 409)
        return

    python = HOME / "env" / "whisper" / "python" / "python.exe"
    script = HOME / "src" / "test_audio_device.py"
    if not python.is_file() or not script.is_file():
        _send_json(handler, {
            "ok": False,
            "index": index,
            "error": "Microphone test is unavailable: the whisper interpreter or "
                     "src\\test_audio_device.py is missing.",
        })
        return

    cross_acquired = False
    mic_token = None
    mic_acquired = False
    capturing_set = False

    def _reply(payload: dict, status: int = 200) -> None:
        # Only a completed measurement can qualify (or disqualify) this index
        # for Use; guard refusals leave any earlier test result untouched.
        if "verdict" in payload:
            _voice_record_test(index, payload)
        _send_json(handler, payload, status)

    try:
        if audio_engine is not None:
            try:
                cross_acquired = bool(audio_engine.acquire_cross_process_lock())
            except Exception as exc:
                cross_acquired = False
                reason = "could not acquire audio device lock: " + redact(str(exc))
                _reply({
                    "ok": False,
                    "index": index,
                    "error": reason + _voice_unavailable_hint(reason),
                }, 409)
                return
            if not cross_acquired:
                reason = "audio device is in use by another Alan process"
                _reply({
                    "ok": False,
                    "index": index,
                    "error": reason + _voice_unavailable_hint(reason),
                }, 409)
                return

        if audio_coordinator is not None:
            try:
                mic_token = audio_coordinator.reserve_mic(timeout=0.0)
            except Exception as exc:
                mic_token = None
                reason = "could not reserve microphone: " + redact(str(exc))
                _reply({
                    "ok": False,
                    "index": index,
                    "error": reason + _voice_unavailable_hint(reason),
                }, 409)
                return
            if mic_token is None:
                reason = "microphone is in use — try again"
                _reply({
                    "ok": False,
                    "index": index,
                    "error": reason + _voice_unavailable_hint(reason),
                }, 409)
                return

        mic_acquired = _mic_lock.acquire(blocking=False)
        if not mic_acquired:
            _reply({
                "ok": False,
                "index": index,
                "error": "microphone session already in progress",
            }, 409)
            return

        capturing_set = True
        voice_state["capturing"] = True
        seconds_arg = str(int(VOICE_TEST_DEVICE_SECONDS)) \
            if float(VOICE_TEST_DEVICE_SECONDS).is_integer() \
            else str(VOICE_TEST_DEVICE_SECONDS)
        try:
            completed = subprocess.run(
                [str(python), str(script), "--index", str(index),
                 "--seconds", seconds_arg],
                capture_output=True,
                text=True,
                timeout=VOICE_TEST_DEVICE_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            _reply({
                "ok": False,
                "index": index,
                "result": None,
                "verdict": f"Microphone test timed out after "
                           f"{int(VOICE_TEST_DEVICE_TIMEOUT)} seconds.",
            })
            return
        except OSError as exc:
            verdict = "Could not test this microphone: " + redact(str(exc))
            _reply({
                "ok": False,
                "index": index,
                "result": None,
                "verdict": verdict + _voice_unavailable_hint(verdict),
            })
            return
        _reply(_voice_test_result_payload(completed, index))
    except Exception as exc:
        verdict = "Could not test this microphone: " + redact(
            f"{type(exc).__name__}: {exc}"
        )
        _reply({
            "ok": False,
            "index": index,
            "result": None,
            "verdict": verdict + _voice_unavailable_hint(verdict),
        })
    finally:
        # Every exit path releases every guard, including timeouts and errors.
        if capturing_set:
            voice_state["capturing"] = False
        if mic_acquired:
            _mic_lock.release()
        if mic_token is not None and audio_coordinator is not None:
            try:
                audio_coordinator.release_mic(mic_token)
            except Exception:
                pass
        if cross_acquired and audio_engine is not None:
            try:
                audio_engine.release_cross_process_lock()
            except Exception:
                pass


def _handle_voice_use_device(handler, data: dict) -> None:
    """POST /api/voice/use-device: only accepts a listed INPUT device."""
    valid, index = _valid_voice_device_index(data.get("index"))
    if not valid:
        _send_json(handler, {
            "ok": False,
            "error": "index must be an integer between 0 and "
                     f"{VOICE_TEST_DEVICE_INDEX_MAX}",
        }, 400)
        return

    with _voice_control_lock:
        listen_active = bool(_voice_control.get("active"))
    if listen_active or bool(voice_state.get("capturing")):
        _send_json(handler, {
            "ok": False,
            "error": "Finish or cancel the current recording before changing the microphone.",
        }, 409)
        return

    matches = [item for cached_index, item in _voice_cached_input_devices()
               if cached_index == index]
    if len(matches) != 1:
        _send_json(handler, {
            "ok": False,
            "error": "Choose an INPUT index from the last List microphones result.",
        }, 400)
        return

    blocker = _voice_use_test_blocker(index)
    if blocker:
        _send_json(handler, {"ok": False, "error": blocker}, 409)
        return

    payload = _voice_use_device_payload(index)
    if payload.get("ok"):
        warning = _voice_stale_device_warning(index, matches[0])
        if warning:
            payload["message"] = str(payload.get("message") or "") + warning
            payload["stale_device_warning"] = warning.strip()
    _send_json(handler, payload)


def _chat_response(
    text: str,
    alan,
    allowed_tools: frozenset[str] | None = None,
    turn_timeout: float | None = None,
) -> dict:
    # A turn that explicitly forbids tools must not be intercepted by the
    # deterministic provider shortcuts either. They bypass the planner's
    # allow-list and ``_describe()`` calls runtime diagnostics, which is exactly
    # the unsolicited inventory this regression exposed.
    no_tools = tools_disallowed(text)
    if no_tools:
        allowed_tools = frozenset()

    if not no_tools:
        # A message that carries credentials, or asks to wire up a provider, is
        # answered deterministically: it is parsed, checked against the endpoint,
        # saved and loaded without the key ever entering the model's context.
        try:
            handled = provider_setup.maybe_handle(alan, text)
        except Exception as exc:  # noqa: BLE001 - never lose the message to this
            handled = "Provider setup failed: " + redact(
                f"{type(exc).__name__}: {exc}"
            )
        if handled is not None:
            return {
                "reply": handled,
                "sensitive": bool(looks_like_api_key(text)),
                "diagram": False,
            }

        configured = configure_provider_from_message(text)
        if configured is not None:
            return configured
        if provider_setup_requested(text):
            return {
                "reply": (
                    "Send the provider name and API key together in one message. "
                    "Alan is free-models only: NVIDIA (nvapi-...), Groq (gsk_...), "
                    "OpenRouter with a model id ending in :free, or local Ollama. "
                    "A supported key is saved locally and never sent to the model."
                )
            }
    if alan is None:
        return {"reply": "[Alan not initialized]", "diagram": False}
    try:
        # Keep the legacy call shape for unrestricted turns: older Alan stubs
        # and integrations accept only ``text``. Restricted turns must carry
        # the empty allow-list explicitly. ``turn_timeout`` is only forwarded
        # when set so ``None`` does not break those signatures either.
        ask_kwargs = {} if turn_timeout is None else {"turn_timeout": turn_timeout}
        if allowed_tools is None:
            reply = alan.ask(text, **ask_kwargs)
        else:
            reply = alan.ask(text, allowed_tools=allowed_tools, **ask_kwargs)
        meta = getattr(alan, "last_response_meta", {}) or {}
        return {
            "reply": reply,
            "diagram": "architect" in text.lower(),
            "provider": meta.get("provider", ""),
            "model": meta.get("model", ""),
            "local": meta.get("local", False),
            "retry_count": meta.get("retry_count", 0),
            "fallback": meta.get("fallback", False),
            "trace_id": meta.get("trace_id", ""),
        }
    except Exception as exc:
        return {
            "reply": "[ERROR] " + redact(f"{type(exc).__name__}: {exc}"),
            "diagram": False,
        }


def _hands_free_speak(text: str) -> bool:
    """Speak a hands-free turn and report whether playback was accepted.

    The microphone is paused only once the TTS adapter exists and there is
    something to say.  Any refusal, exception or empty result releases the
    capture gate immediately so the mic can never be stranded.
    """
    output = NeonHandler.speech_output or _active_speech_output()
    if output is None or not text:
        return False
    # Pause before queueing, not after: synthesis as well as playback must be
    # protected from being transcribed as a second user turn.  The request id
    # is bound before speak() so even an immediate playback callback is
    # attributable to exactly this transaction.
    request_id = uuid.uuid4().hex
    if hands_free is not None:
        if hasattr(hands_free, "begin_playback_request"):
            hands_free.begin_playback_request(request_id)
        hands_free.pause_capture()
    try:
        # Headless/adapter implementations with the older speak(text)
        # signature remain compatible; real NeonSpeechOutput accepts the
        # request id and uses it for stale-safe callbacks.
        params = inspect.signature(output.speak).parameters
        if "request_id" in params:
            accepted = output.speak(text, request_id=request_id)
        else:
            accepted = output.speak(text)
    except Exception:
        if hands_free is not None:
            if hasattr(hands_free, "begin_playback_request"):
                hands_free.begin_playback_request("")
            hands_free.release_capture()
        logger.exception("hands-free speech failed")
        return False
    if accepted is False:
        if hands_free is not None:
            if hasattr(hands_free, "begin_playback_request"):
                hands_free.begin_playback_request("")
            hands_free.release_capture()
        return False
    return True


def _hands_free_respond(text: str) -> bool:
    """Run a hands-free command and report whether speech was accepted.

    LLM work does not pause the microphone.  Only a reply that actually
    reaches the TTS adapter pauses capture, and the playback-finished callback
    resumes it.
    """
    text = (text or "").strip()
    if not text:
        return False
    if _is_suspect_transcript(text):
        _log_suspect_transcript(len(text))
        return _hands_free_speak(SUSPECT_TRANSCRIPT_MESSAGE)
    try:
        with _alan_lock:
            alan = NeonHandler.alan
            allowed_tools = frozenset() if tools_disallowed(text) else None
    except Exception as exc:
        # No pause happened on this path, so there is nothing to release.
        logger.exception("hands-free respond failed: %s", exc)
        return False
    # Release _alan_lock around the slow LLM generation so typed chat and
    # hands-free turns are not serialized behind a single model call.
    # alan.ask() manages its own concurrency via self._lock.  A bounded
    # turn_timeout keeps hands-free from blocking for minutes behind a typed
    # chat generation; on timeout it returns a busy reply and releases the mic.
    result = _chat_response(
        text, alan, allowed_tools=allowed_tools, turn_timeout=10.0
    )
    reply = result.get("reply", "")
    if not reply:
        return False
    return _hands_free_speak(str(reply))


def create_hands_free_manager(alan=None):
    """Build the desktop's single continuous-listening manager."""
    from ..voice import (
        new_control_path,
        recorder_command,
        write_stop_request,
    )
    from .hands_free import HandsFreeManager

    settings = load_settings().voice
    manager = HandsFreeManager(
        settings=settings,
        command_builder=lambda settings, **kwargs: recorder_command(settings, **kwargs),
        process_factory=subprocess.Popen,
        control_path_factory=new_control_path,
        write_control=write_stop_request,
        speak=_hands_free_speak,
        respond=_hands_free_respond,
        stop_speaking=lambda: (
            (_active_speech_output().stop())
            if _active_speech_output() is not None else None
        ),
        speaking=_speech_is_playing,
        mic_lock=_mic_lock,
    )
    # When TTS playback drains, return the session to LISTENING so the user
    # can speak again without a wake phrase.  Also resume microphone capture
    # after the echo tail so Alan's own voice is no longer filtered out.
    manager._on_playback_finished = manager.on_playback_finished
    output = _active_speech_output()
    if output is not None and hasattr(output, "set_playback_callbacks"):
        output.set_playback_callbacks(
            started=manager.on_playback_started,
            finished=manager.on_playback_finished,
        )
    return manager


def _public_custom_provider(provider: dict) -> dict:
    public = {key: value for key, value in provider.items() if key != "api_key"}
    public["has_key"] = bool(provider.get("api_key"))
    return public


class NeonHandler(BaseHTTPRequestHandler):
    alan = None
    speech_output = None

    def end_headers(self):
        """Add the headers every response needs, including error pages.

        Overriding here rather than at each call site means a route added later
        cannot forget them: the UI must not be frameable (clickjacking its own
        controls), sniffed (a JSON body rendered as HTML), or cached.
        """
        try:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Cache-Control", "no-store")
        except Exception:
            pass
        super().end_headers()

    def _guard_request(self, *, api: bool, require_token: bool = True) -> bool:
        """Reject requests a browser page could forge. Returns False after replying.

        Three independent checks, each aimed at a different way a page reaches
        a loopback service: a foreign ``Host`` (DNS rebinding), a foreign
        ``Origin`` (cross-site POST), and -- when ``start_server`` installed
        one -- a missing per-launch token. Local tools that forge all three are
        outside this threat model: they already run as the user.

        ``require_token=False`` is for read-only liveness probes only. The wake
        listener is a separate process that polls ``/api/status`` to decide
        whether the desktop is running; it cannot know a per-launch token and
        stops polling once a 200 arrives. Host and Origin checks still apply,
        so a browser page cannot read the status either.
        """
        host = self.headers.get("Host", "")
        if not _loopback_host(host):
            self.send_error(403, "forbidden host")
            return False
        origin = self.headers.get("Origin")
        if origin:
            port = self.server.server_address[1]
            if not _origin_matches(origin, host, port):
                self.send_error(403, "forbidden origin")
                return False
        if api and require_token:
            token = getattr(self.server, "alan_token", "") or ""
            if token:
                supplied = self.headers.get(TOKEN_HEADER, "")
                try:
                    ok = hmac.compare_digest(supplied, token)
                except TypeError:
                    ok = False
                if not ok:
                    self.send_error(403, "missing or invalid token")
                    return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        # Synthetic handlers (unit tests call this method unbound) carry no
        # request metadata, so there is nothing to enforce and no send_error
        # to reject with. Only real requests are guarded.
        if isinstance(self, BaseHTTPRequestHandler) and not self._guard_request(
            api=path.startswith("/api/"),
            require_token=path != "/api/status",
        ):
            return

        if path == "/api/status":
            with _alan_lock:
                alan = NeonHandler.alan
            # The wake listener polls this without a token, so the endpoint
            # cannot require one. It must not hand runtime details (models,
            # agents, paths) to a caller that cannot prove it is the page the
            # token was issued to.
            token = getattr(self.server, "alan_token", "") or ""
            supplied = self.headers.get(TOKEN_HEADER, "")
            try:
                trusted = bool(token) and hmac.compare_digest(supplied, token)
            except TypeError:
                trusted = False
            data = {}
            if not trusted:
                data = {"ok": True}
            elif alan is not None:
                try:
                    data = alan.runtime.status()
                except Exception as e:
                    data = {"error": redact(str(e))}
            out = json.dumps(data, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/model":
            with _alan_lock:
                alan = NeonHandler.alan
            text = ""
            if alan is not None:
                try:
                    text = alan.describe()
                    st = alan.runtime.status()
                    text = f"Provider: {text}\n\n" + json.dumps(st.get("models", {}), indent=2, default=str)
                except Exception as e:
                    text = redact(str(e))
            out = json.dumps({"text": text, "provider": text.split(chr(10))[0] if text else ""}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/memory":
            with _alan_lock:
                alan = NeonHandler.alan
            text = ""
            if alan is not None:
                try:
                    st = alan.runtime.status()
                    mem = st.get("memory", {})
                    text = f"Backend: {mem.get('backend')}\nNote: {mem.get('note')}\nPending: {alan.pending_memories()}\n"
                    # recall recent
                    try:
                        items = alan.memory.recall("", limit=10) if hasattr(alan.memory, "recall") else []
                        if items:
                            text += "\nRecent memories:\n" + "\n".join(f"- {getattr(i,'content',i)}" for i in items)
                    except Exception:
                        pass
                except Exception as e:
                    text = redact(str(e))
            out = json.dumps({"text": text}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/tools":
            with _alan_lock:
                alan = NeonHandler.alan
            tools = []
            if alan is not None:
                try:
                    tools = [s.name for s in alan.runtime.tools()]
                except Exception as e:
                    tools = [redact(str(e))]
            out = json.dumps({"tools": tools}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/agents":
            with _alan_lock:
                alan = NeonHandler.alan
            agents = []
            if alan is not None:
                try:
                    st = alan.runtime.status()
                    agents = st.get("agents", [])
                except Exception as e:
                    agents = [redact(str(e))]
            out = json.dumps({"agents": agents}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/sessions":
            # ``Path`` is imported at module scope. Re-importing it here made it
            # function-local, so the later /api/diagnostics branch referenced
            # an unbound local and closed the connection with no response.
            names = []
            try:
                from alan.config import SESSION_DIR
                names = sorted(p.stem for p in SESSION_DIR.glob("*.json"))
            except Exception as e:
                names = [redact(str(e))]
            out = json.dumps({"sessions": names}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/settings":
            info = {}
            try:
                from alan.config import API_KEY_ENV, SETTINGS_FILE, get_api_key
                settings_text = SETTINGS_FILE.read_text() if SETTINGS_FILE.exists() else ""
                info = {
                    "provider_keys": {
                        name: bool(get_api_key(name)) for name in API_KEY_ENV
                    },
                    "vision_base_url": os.environ.get("VISION_BASE_URL", ""),
                    "vision_api_key_set": bool(os.environ.get("VISION_API_KEY")),
                    "vision_model": os.environ.get("VISION_MODEL", ""),
                }
                # parse openai base_url/model from settings.toml
                import re
                m = re.search(r"\[openai\](.*?)(?=\n\[|$)", settings_text, re.S)
                if m:
                    sec = m.group(1)
                    bm = re.search(r'base_url\s*=\s*"([^"]*)"', sec)
                    mm = re.search(r'model\s*=\s*"([^"]*)"', sec)
                    if bm: info["openai_base_url"] = bm.group(1)
                    if mm: info["openai_model"] = mm.group(1)
                else:
                    info["openai_base_url"] = ""
                    info["openai_model"] = ""
            except Exception as e:
                info = {"error": redact(str(e))}
            out = json.dumps(info, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/diagnostics":
            import sys
            import hashlib
            from alan.desktop import credentials as creds_module

            # Compute a short hash of the provider_setup module source so
            # operators can verify which version is actually loaded.
            creds_path = creds_module.__file__
            creds_hash = ""
            try:
                with open(creds_path, "rb") as f:
                    creds_hash = hashlib.sha256(f.read()).hexdigest()[:16]
            except Exception:
                creds_hash = "unavailable"

            diag = {
                "pid": os.getpid(),
                "ppid": os.getppid(),
                "interpreter": sys.executable,
                "project_root": str(Path(__file__).resolve().parents[3]),
                "port": PORT,
                "httpd_running": self.server is not None,
                "alan_initialized": NeonHandler.alan is not None,
                "provider_setup_module": creds_path,
                "provider_setup_hash": creds_hash,
            }
            try:
                from alan.config import LOG_DIR
                log_files = []
                if LOG_DIR.exists():
                    for p in sorted(LOG_DIR.glob("*.log")):
                        log_files.append({"name": p.name, "size": p.stat().st_size})
                diag["log_files"] = log_files
            except Exception:
                diag["log_files"] = []
            out = json.dumps(diag, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/providers":
            out_data = {"builtin": [], "custom": []}
            try:
                from alan.config import PROVIDER_NAMES, API_KEY_ENV, get_api_key, load_custom_providers
                for name in PROVIDER_NAMES:
                    key = get_api_key(name) or ""
                    out_data["builtin"].append({
                        "name": name,
                        "env": API_KEY_ENV.get(name, ""),
                        "has_key": bool(key),
                    })
                out_data["custom"] = [
                    _public_custom_provider(provider)
                    for provider in load_custom_providers()
                ]
            except Exception as e:
                out_data["error"] = redact(str(e))
            out = json.dumps(out_data, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/hands-free/status":
            if hands_free is None:
                _send_json(self, {
                    "enabled": False,
                    "awake": False,
                    "running": False,
                    "note": "hands-free is not initialized",
                })
            else:
                _send_json(self, hands_free.status())
            return

        if path == "/api/voice/status":
            _send_json(self, _voice_status_payload())
            return

        if path == "/api/tts/status":
            _send_json(self, _tts_status_payload())
            return

        if path == "/api/voice/diagnostics":
            # Read-only facts for the UI's diagnostics panel. No mic, no
            # sidecar launch, no listen() and no secrets leave this endpoint.
            _send_json(self, _voice_diagnostics_payload())
            return

        if path == "/api/voice/devices":
            # Opt-in only: the page calls this from the List microphones
            # button. No device is opened or read by the desktop process.
            _send_json(self, _voice_devices_payload())
            return

        if path == "/api/door-watch/snapshot":
            # One raw Samsung frame for the Vision panel's door-area overlay.
            # The URL is read from the watcher config; clients cannot point this
            # endpoint at an arbitrary host.
            with _alan_lock:
                alan = NeonHandler.alan
            door_watch = getattr(getattr(alan, "runtime", None), "door_watch", None) if alan is not None else None
            if door_watch is None:
                _send_json(self, {"ok": False, "error": "Door watch is not available"})
                return
            try:
                with urllib.request.urlopen(
                    door_watch.config.snapshot_url, timeout=3.0
                ) as response:
                    payload = response.read(4 * 1024 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
            except Exception as e:
                _send_json(self, {"ok": False, "error": redact(str(e))})
            return

        if path == "/api/door-watch/status":
            with _alan_lock:
                alan = NeonHandler.alan
            status = {"ok": False, "error": "Alan not initialized"}
            if alan is not None:
                door_watch = getattr(getattr(alan, "runtime", None), "door_watch", None)
                if door_watch is None:
                    status = {"ok": False, "error": "Door watch is not available"}
                else:
                    try:
                        status = door_watch.status()
                        status["ok"] = True
                    except Exception as e:
                        status = {"ok": False, "error": redact(str(e))}
            _send_json(self, status)
            return

        if path == "/api/vision/status":
            with _alan_lock:
                alan = NeonHandler.alan
            status = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    status = runtime.vision._camera_status()
                    status["ok"] = True
                    status["preview_active"] = runtime.vision._preview_active
                except Exception as e:
                    status = {"ok": False, "error": redact(str(e))}
            out = json.dumps(status, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/vision/camera/frame":
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._preview_frame()
                    result["ok"] = result.get("ok", False)
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/" or path == "":
            path = "/index.html"
        full = (RESOURCES / path.lstrip("/")).resolve()
        try:
            full.relative_to(RESOURCES.resolve())
        except ValueError:
            self.send_error(403)
            return
        if not full.is_file():
            self.send_error(404)
            return
        data = full.read_bytes()
        if path == "/index.html" or path == "/":
            key = os.environ.get("OPENWEATHER_API_KEY", "")
            text = data.decode("utf-8")
            text = text.replace('window.OWM_KEY = "";', f'window.OWM_KEY = "{key}";')
            token = getattr(self.server, "alan_token", "") or ""
            if token:
                bootstrap = _TOKEN_BOOTSTRAP % json.dumps(token)
                lowered = text.lower()
                head = lowered.find("<head")
                if head != -1:
                    close = text.find(">", head)
                    if close != -1:
                        text = text[: close + 1] + bootstrap + text[close + 1:]
                else:
                    text = bootstrap + text
            data = text.encode("utf-8")
        ctype = "text/html; charset=utf-8"
        if path.endswith(".css"):
            ctype = "text/css"
        elif path.endswith(".js"):
            ctype = "application/javascript"
        elif path.endswith(".png"):
            ctype = "image/png"
        elif path.endswith(".ico"):
            ctype = "image/x-icon"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urlparse(self.path)
        if isinstance(self, BaseHTTPRequestHandler) and not self._guard_request(
            api=True
        ):
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            length = 0
        if length > MAX_REQUEST_BODY:
            self.send_error(413, "request body too large")
            return
        body = self.rfile.read(length)
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            data = {}

        if parsed.path in ("/api/hands-free/start", "/api/hands-free/stop"):
            if hands_free is None:
                _send_json(self, {
                    "ok": False,
                    "error": "hands-free is not initialized",
                }, 503)
                return
            if parsed.path.endswith("/start"):
                ok, note = hands_free.start()
            else:
                ok, note = hands_free.stop()
            payload = {"ok": bool(ok), "note": note}
            try:
                payload["status"] = hands_free.status()
            except Exception:
                pass
            _send_json(self, payload)
            return

        if parsed.path in ("/api/hands-free/mute", "/api/hands-free/unmute"):
            if hands_free is None:
                _send_json(self, {
                    "ok": False,
                    "error": "hands-free is not initialized",
                }, 503)
                return
            if parsed.path.endswith("/mute"):
                ok = hands_free.mute_microphone()
            else:
                ok = hands_free.unmute_microphone()
            payload = {"ok": bool(ok)}
            try:
                payload["status"] = hands_free.status()
            except Exception:
                pass
            _send_json(self, payload)
            return

        if parsed.path == "/api/chat":
            text = (data.get("message") or "").strip()
            if _is_suspect_transcript(text):
                # A stuck transcript must not reach the model. Length only:
                # the rejected text stays out of the log.
                _log_suspect_transcript(len(text))
                _send_json(self, {
                    "ok": False,
                    "suspect": True,
                    "reply": SUSPECT_TRANSCRIPT_MESSAGE,
                    "detail": text[:200],
                })
                return
            with _alan_lock:
                alan = NeonHandler.alan
                # Carry the user's tool restriction across the HTTP boundary.
                # Without this the planner saw ``None`` and treated an explicit
                # "do not use any tools" as permission to use every tool.
                allowed_tools = frozenset() if tools_disallowed(text) else None
            # Release _alan_lock around the slow LLM generation so typed chat
            # and hands-free turns are not serialized behind a single model
            # call. alan.ask() manages its own concurrency via self._lock.
            result = _chat_response(text, alan, allowed_tools=allowed_tools)
            with _alan_lock:
                if result.pop("configured", False):
                    ok, err = _reinit_alan(self)
                    if not ok:
                        result["reply"] = (
                            "The key was saved locally, but Alan could not reload: "
                            + redact(str(err))
                        )
                # Speak the reply aloud if non-empty and speech output is available
                reply = result.get("reply", "")
                if reply and NeonHandler.speech_output is not None:
                    try:
                        NeonHandler.speech_output.speak(reply)
                    except Exception:
                        pass
            out = json.dumps(result).encode("utf-8")

        elif parsed.path == "/api/new_chat":
            with _alan_lock:
                alan = NeonHandler.alan
                if alan is not None:
                    try:
                        alan.reset()
                    except Exception as e:
                        pass
            out = json.dumps({"ok": True}).encode("utf-8")

        elif parsed.path == "/api/settings":
            with _alan_lock:
                result = {"ok": False, "message": "Alan not initialized"}
                try:
                    from alan.config import CONFIG_DIR, ENV_FILE, SETTINGS_FILE
                    from .credentials import save_provider_api_keys
                    from dotenv import set_key

                    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
                    def set_env(key, val):
                        set_key(str(ENV_FILE), key, str(val), quote_mode="always")
                        os.environ[key] = str(val)

                    provider_keys = data.get("provider_keys", {})
                    save_provider_api_keys(provider_keys)
                    if "openai_key" in data and data.get("openai_key"):
                        set_env("OPENAI_API_KEY", data["openai_key"])
                    if "vision_base_url" in data:
                        set_env("VISION_BASE_URL", data["vision_base_url"])
                    if "vision_api_key" in data and data.get("vision_api_key"):
                        set_env("VISION_API_KEY", data["vision_api_key"])
                    if "vision_model" in data:
                        set_env("VISION_MODEL", data["vision_model"])
                    # Update settings.toml openai section
                    if SETTINGS_FILE.exists():
                        st = SETTINGS_FILE.read_text()
                        if "openai_base_url" in data and data.get("openai_base_url"):
                            import re
                            st = re.sub(r'(\[openai\][^\[]*?base_url\s*=\s*")([^"]*)(")', lambda m: m.group(1) + data["openai_base_url"] + m.group(3), st, count=1, flags=re.S)
                        if "openai_model" in data and data.get("openai_model"):
                            import re
                            st = re.sub(r'(\[openai\][^\[]*?model\s*=\s*")([^"]*)(")', lambda m: m.group(1) + data["openai_model"] + m.group(3), st, count=1, flags=re.S)
                        SETTINGS_FILE.write_text(st, encoding="utf-8")

                    # Safely re-init Alan: construct new instance first, then
                    # close old one, then publish atomically.
                    from alan.assistant import Alan
                    new_alan = Alan()
                    try:
                        new_alan.start_scheduler()
                    except Exception:
                        pass
                    old_alan = self.alan
                    if old_alan is not None:
                        try:
                            old_alan.close()
                        except Exception:
                            pass
                    self.alan = new_alan
                    NeonHandler.alan = new_alan
                    result = {"ok": True, "message": "Settings saved and Alan re-initialized."}
                except Exception as e:
                    result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        elif parsed.path == "/api/providers":
            with _alan_lock:
                result = {"ok": False, "message": ""}
                try:
                    from alan.config import load_custom_providers, save_custom_providers

                    action = (data.get("action") or "save").strip().lower()
                    items = load_custom_providers()

                    if action == "delete":
                        name = (data.get("name") or "").strip()
                        before = len(items)
                        items = [x for x in items if x.get("name") != name]
                        if len(items) == before:
                            result = {"ok": False, "message": f"No provider named {name!r}"}
                        else:
                            save_custom_providers(items)
                            ok, err = _reinit_alan(self)
                            result = {
                                "ok": ok,
                                "message": "Provider deleted." if ok else f"Deleted, but reload failed: {err}",
                            }

                    elif action == "test":
                        from openai import OpenAI

                        base_url = (data.get("base_url") or "").strip()
                        api_key = (data.get("api_key") or "").strip()
                        model = (data.get("model") or "").strip()
                        if not base_url or not model:
                            result = {"ok": False, "message": "Base URL and model are required."}
                        elif not api_key:
                            result = {"ok": False, "message": "API key is required."}
                        else:
                            client = OpenAI(api_key=api_key, base_url=base_url, timeout=60.0)
                            resp = client.chat.completions.create(
                                model=model,
                                messages=[{"role": "user", "content": "Reply with exactly: OK"}],
                                max_tokens=64,
                            )
                            text = (resp.choices[0].message.content or "").strip()
                            if not text:
                                text = "(connected, model returned an empty message)"
                            result = {"ok": True, "message": f"Connected. Model replied: {text[:120]}"}

                    else:
                        name = (data.get("name") or "").strip().lower()
                        for ch in " /\\":
                            name = name.replace(ch, "-")
                        base_url = (data.get("base_url") or "").strip()
                        api_key = (data.get("api_key") or "").strip()
                        model = (data.get("model") or "").strip()
                        label = (data.get("label") or name).strip()
                        try:
                            priority = int(data.get("priority") or 1)
                        except Exception:
                            priority = 1
                        if not name or not base_url or not model:
                            result = {"ok": False, "message": "Name, Base URL and Model are required."}
                        elif not api_key and not data.get("keep_key"):
                            result = {"ok": False, "message": "API key is required."}
                        else:
                            existing = next((x for x in items if x.get("name") == name), None)
                            if not api_key and existing:
                                api_key = existing.get("api_key", "")
                            entry = {
                                "name": name,
                                "label": label,
                                "base_url": base_url,
                                "api_key": api_key,
                                "model": model,
                                "priority": priority,
                            }
                            items = [x for x in items if x.get("name") != name]
                            items.append(entry)
                            save_custom_providers(items)
                            ok, err = _reinit_alan(self)
                            result = {
                                "ok": ok,
                                "message": f"Saved {label}. Alan reloaded." if ok
                                else f"Saved, but reload failed: {err}",
                            }
                except Exception as e:
                    result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        elif parsed.path == "/api/notify":
            title = data.get("title", "Alan")
            message = data.get("message", "")
            if NOTIFY_CALLBACK is not None:
                try:
                    NOTIFY_CALLBACK(title, message)
                    result = {"ok": True}
                except Exception as e:
                    result = {"ok": False, "message": redact(str(e))}
            else:
                result = {"ok": False, "message": "No notifier"}
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        elif parsed.path == "/api/save_memory":
            with _alan_lock:
                result = {"ok": False, "message": "Alan not initialized"}
                alan = NeonHandler.alan
                if alan is not None:
                    try:
                        path = alan.save_session()
                        # Also store the conversation as a session-level memory.
                        try:
                            if MemoryItem is not None and getattr(alan, "memory", None) is not None:
                                convo = "\n".join(
                                    f"{m.get('role','?')}: {m.get('content','')}"
                                    for m in getattr(alan, "history", [])
                                )
                                if convo.strip():
                                    alan.memory.remember(MemoryItem(
                                        content=f"Saved session {alan.session_id}:\n{convo}",
                                        level=MemoryLevel.L2_SESSION,
                                        source="desktop",
                                    ))
                        except Exception:
                            pass
                        result = {"ok": True, "message": f"Session saved: {path}"}
                    except Exception as e:
                        result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            out = json.dumps(result).encode("utf-8")

        elif parsed.path == "/api/vision":
            prompt = data.get("prompt") or "Describe this image in detail."
            credential_result = configure_provider_from_message(prompt)
            if credential_result is not None:
                result = credential_result
                if result.pop("configured", False):
                    with _alan_lock:
                        ok, err = _reinit_alan(self)
                    if not ok:
                        result["reply"] = (
                            f"The key was saved locally, but Alan could not reload: {err}"
                        )
            elif provider_setup_requested(prompt):
                result = {
                    "reply": "Send the supported provider name and API key together in one message. Alan will save it locally without sending it to the model."
                }
            elif not VISION_AVAILABLE:
                result = {"reply": "[vision toolkit not available]"}
            else:
                try:
                    imgs = data.get("images") or ([data.get("image")] if data.get("image") else [])
                    imgs = [ (i if str(i).startswith("data:") else "data:image/png;base64," + str(i)) for i in imgs if i ]
                    if len(imgs) == 1:
                        reply = describe_image(imgs[0], prompt)
                    else:
                        reply = describe_image(imgs, prompt)
                except Exception as e:
                    reply = f"[vision error] {type(e).__name__}: {e}"
                result = {"reply": reply}
            out = json.dumps(result).encode("utf-8")

        elif parsed.path == "/api/vision/status":
            with _alan_lock:
                alan = NeonHandler.alan
            status = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    status = runtime.vision._camera_status()
                    status["ok"] = True
                    status["preview_active"] = runtime.vision._preview_active
                except Exception as e:
                    status = {"ok": False, "error": redact(str(e))}
            out = json.dumps(status, default=str).encode("utf-8")

        elif parsed.path == "/api/vision/camera/start":
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._start_camera()
                    result["ok"] = True
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")

        elif parsed.path == "/api/vision/camera/stop":
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._stop_camera()
                    result["ok"] = True
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")

        elif parsed.path == "/api/vision/camera/preview/start":
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._preview_start()
                    result["ok"] = True
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")

        elif parsed.path == "/api/vision/camera/preview/stop":
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._preview_stop_tool()
                    result["ok"] = True
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")

        elif parsed.path == "/api/vision/camera/frame":
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._preview_frame()
                    result["ok"] = result.get("ok", False)
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")

        elif parsed.path == "/api/vision/analyze":
            prompt = data.get("prompt") or DEFAULT_ANALYSIS_PROMPT
            with _alan_lock:
                alan = NeonHandler.alan
            result = {"ok": False, "error": "Alan not initialized"}
            runtime = getattr(alan, "runtime", None)
            if runtime is not None and hasattr(runtime, "vision") and runtime.vision is not None:
                try:
                    result = runtime.vision._analyze(prompt)
                    result["ok"] = True
                except Exception as e:
                    result = {"ok": False, "error": redact(str(e))}
            out = json.dumps(result, default=str).encode("utf-8")

        elif parsed.path in (
            "/api/door-watch/start",
            "/api/door-watch/stop",
            "/api/door-watch/roi",
            "/api/door-watch/process",
        ):
            action = parsed.path.rsplit("/", 1)[-1]
            with _alan_lock:
                alan = NeonHandler.alan
            door_watch = getattr(getattr(alan, "runtime", None), "door_watch", None) if alan is not None else None

            def _dw_payload(ok: bool, error: str = "") -> dict:
                payload: dict = {}
                if door_watch is not None:
                    try:
                        payload = door_watch.status()
                    except Exception as e:
                        error = error or f"{type(e).__name__}: {e}"
                payload["ok"] = bool(ok) and not error
                if error:
                    payload["error"] = redact(error)
                return payload

            if door_watch is None:
                result = {"ok": False, "error": "Door watch is not available"}
            elif action == "start":
                try:
                    started = door_watch.start()
                    result = _dw_payload(started, "" if started else "Door watch is disabled")
                except Exception as e:
                    result = _dw_payload(False, f"{type(e).__name__}: {e}")
            elif action == "stop":
                try:
                    door_watch.stop()
                    result = _dw_payload(True)
                except Exception as e:
                    result = _dw_payload(False, f"{type(e).__name__}: {e}")
            elif action == "roi":
                raw_roi = data.get("roi")
                if not isinstance(raw_roi, (list, tuple)) or len(raw_roi) != 4:
                    raw_roi = [
                        data.get("x", 0.25),
                        data.get("y", 0.10),
                        data.get("width", 0.50),
                        data.get("height", 0.60),
                    ]
                try:
                    door_watch.set_roi(raw_roi)
                    result = _dw_payload(True)
                except Exception as e:
                    result = _dw_payload(False, f"{type(e).__name__}: {e}")
            elif action == "process":
                try:
                    greeted = door_watch.process_once()
                    result = _dw_payload(True)
                    result["greeted"] = bool(greeted)
                except Exception as e:
                    result = _dw_payload(False, f"{type(e).__name__}: {e}")
            else:
                result = {"ok": False, "error": f"Unknown door-watch action: {action}"}
            out = json.dumps(result, default=str).encode("utf-8")

        # ---- TTS: audible output control ----------------------------------

        elif parsed.path == "/api/tts/status":
            _send_json(self, _tts_status_payload())
            return

        elif parsed.path == "/api/tts/stop":
            output = _active_speech_output()
            if output is None:
                _send_json(self, {
                    "ok": False,
                    "error": "speech output is not available",
                })
                return
            try:
                output.stop()
                _send_json(self, {"ok": True, "status": _tts_status_payload()})
            except Exception as exc:  # noqa: BLE001 - stop must report truth
                _send_json(self, {
                    "ok": False,
                    "error": redact(f"{type(exc).__name__}: {exc}"),
                })
            return

        # ---- Talk mode: voice input --------------------------------------

        elif parsed.path == "/api/voice/status":
            # Same payload as GET /api/voice/status, built in one place.
            _send_json(self, _voice_status_payload())
            return

        elif parsed.path == "/api/voice/stop":
            mode = str(data.get("mode", "")).strip().lower()
            if mode not in ("stop", "cancel"):
                _send_json(
                    self,
                    {"ok": False, "error": "mode must be 'stop' or 'cancel'"},
                    400,
                )
                return
            with _voice_control_lock:
                path = _voice_control["path"]
                active = (
                    bool(path)
                    or bool(voice_state["capturing"])
                    or bool(_voice_control.get("active"))
                )
                written = False
                if active:
                    try:
                        from ..voice import write_stop_request as _write_stop_request
                        written = (
                            _write_stop_request(path, mode) if path else True
                        )
                    except Exception:
                        written = False
                    if written:
                        _voice_control["mode"] = mode
            if not active:
                _send_json(self, {"ok": True, "idle": True})
                return
            if not written:
                _send_json(
                    self,
                    {"ok": False, "error": "could not signal voice capture"},
                    500,
                )
                return
            _send_json(self, {"ok": True, "mode": mode})
            return

        elif parsed.path == "/api/voice/test-device":
            _handle_voice_test_device(self, data)
            return

        elif parsed.path == "/api/voice/use-device":
            _handle_voice_use_device(self, data)
            return

        elif parsed.path == "/api/voice/listen":
            if hands_free is not None and hands_free.owns_mic():
                _send_json(self, {
                    "ok": False,
                    "conflict": True,
                    "error": (
                        "hands-free owns the microphone; stop hands-free first"
                    ),
                }, 409)
                return
            # Visible to /api/voice/stop from the first "Starting voice…"
            # frame, not only once the microphone has actually opened.
            _voice_listen_begin()
            settings = load_settings().voice
            level_payload = _voice_level_payload(settings)

            def _listen_json(payload: dict, status: int = 200) -> None:
                global _voice_last_level
                data = dict(payload)
                data.setdefault("level", level_payload)
                _voice_last_level = dict(data["level"])
                _send_json(self, data, status)

            try:
                from ..voice import (
                    ready as _voice_ready,
                    listen_via_recorder as _voice_listen_recorder,
                    new_control_path as _new_voice_control_path,
                    write_stop_request as _write_stop_request,
                )
            except Exception as e:
                _listen_json({
                    "ok": False,
                    "error": f"voice module unavailable: {type(e).__name__}",
                })
                _voice_listen_end()
                return

            # Ensure the whisper inference sidecar is up; lazily start it on
            # first mic use.
            reachable, note = _voice_ready(settings)
            if not reachable:
                started = False
                if voice_sidecar is not None and hasattr(voice_sidecar, "start_voice_sidecar"):
                    try:
                        started = bool(voice_sidecar.start_voice_sidecar())
                    except Exception as e:
                        _listen_json({
                            "ok": False,
                            "error": (
                                "voice sidecar could not be started: "
                                f"{type(e).__name__}: {e}"
                            ),
                        })
                        _voice_listen_end()
                        return
                if not started:
                    _listen_json({
                        "ok": False,
                        "error": (
                            "voice sidecar could not be started (check "
                            "scripts\\whisper-serve.ps1 and env\\whisper\\python)"
                        ),
                    })
                    _voice_listen_end()
                    return
                # Bounded readiness wait: a slow model load is fine, a wedged
                # sidecar must end in a clear error instead of a hung click.
                deadline = time.monotonic() + VOICE_START_TIMEOUT
                while time.monotonic() < deadline:
                    time.sleep(0.25)
                    reachable, note = _voice_ready(settings)
                    if reachable:
                        break
                if not reachable:
                    _listen_json({
                        "ok": False,
                        "error": f"voice sidecar did not become ready: {note}",
                    })
                    _voice_listen_end()
                    return

            # Echo prevention: never open the mic while Alan is speaking.
            # Reject with HTTP 409 rather than interrupting TTS playback.
            speaking = _speech_is_playing()

            if speaking:
                _listen_json(
                    {"ok": False, "error": "Alan is speaking — wait before talking"},
                    409,
                )
                _voice_listen_end()
                return

            # Cross-process ownership: prevent two Alan processes from
            # independently opening the same physical audio devices.
            cross_lock_acquired = False
            if audio_engine is not None:
                cross_lock_acquired = audio_engine.acquire_cross_process_lock()
                if not cross_lock_acquired:
                    _listen_json(
                        {"ok": False, "error": "audio device is in use by another Alan process"},
                        409,
                    )
                    _voice_listen_end()
                    return

            # Reserve the mic through the shared audio coordinator.  This is
            # the authoritative guard against TTS playback overlap; _mic_lock
            # is kept as a secondary safeguard for the neon HTTP endpoint.
            mic_token = None
            if audio_coordinator is not None:
                mic_token = audio_coordinator.reserve_mic(timeout=0.0)
                if mic_token is None:
                    if cross_lock_acquired:
                        audio_engine.release_cross_process_lock()
                    _listen_json(
                        {"ok": False, "error": "microphone is in use — try again"},
                        409,
                    )
                    _voice_listen_end()
                    return

            # Prevent concurrent microphone capture sessions at the HTTP layer.
            acquired = _mic_lock.acquire(blocking=False)
            if not acquired:
                if mic_token is not None:
                    audio_coordinator.release_mic(mic_token)
                if cross_lock_acquired:
                    audio_engine.release_cross_process_lock()
                _listen_json(
                    {"ok": False, "error": "microphone session already in progress"},
                    409,
                )
                _voice_listen_end()
                return

            detailed = None
            unexpected = None
            try:
                # Tail decay: wait briefly after TTS finishes so speaker
                # sound has decayed before opening the microphone.
                time.sleep(0.5)

                # Re-check speaking state after decay: TTS could have started
                # between the first check and the decay wait.
                speaking = _speech_is_playing()

                if speaking:
                    _listen_json(
                        {"ok": False, "error": "Alan is speaking — wait before talking"},
                        409,
                    )
                    return

                # Private control file: POST /api/voice/stop writes
                # {"mode": "stop"|"cancel"} here and the recorder polls it
                # between microphone frames. Stop/Cancel never kill a process
                # and never open an audio device.
                control_path = _new_voice_control_path()
                with _voice_control_lock:
                    pending_mode = _voice_control["mode"]
                    _voice_control["path"] = control_path
                if pending_mode:
                    _write_stop_request(control_path, pending_mode)

                # Capture with the recorder subprocess under env\whisper\python.
                # It owns the physical microphone for the subprocess lifetime
                # and speaks to the whisper inference sidecar on 8181.  No
                # AudioEngine / 8183 sidecar is needed for the mic button.
                # These limits are Neon-only overrides; settings.toml keeps the
                # CLI / audio-engine timings untouched.
                voice_state["capturing"] = True
                detailed = _voice_listen_recorder(
                    settings,
                    control_path=control_path,
                    max_seconds=VOICE_MAX_SECONDS,
                    no_speech_seconds=VOICE_NO_SPEECH_SECONDS,
                )
            except Exception as e:
                unexpected = e
            finally:
                # Always release every guard, on every outcome.
                voice_state["capturing"] = False
                _mic_lock.release()
                if mic_token is not None:
                    audio_coordinator.release_mic(mic_token)
                if cross_lock_acquired:
                    audio_engine.release_cross_process_lock()
                _clear_voice_control()

            if unexpected is not None:
                reason = redact(f"{type(unexpected).__name__}: {unexpected}")
                _log_voice_listen_outcome("error", settings, elapsed=0.0, detail=reason)
                _listen_json({"ok": False, "error": reason})
                return

            detailed = detailed or {}
            level_payload = _voice_level_from_details(detailed, settings)
            transcript = detailed.get("transcript") or ""
            exit_code = detailed.get("exit_code")
            detail = detailed.get("detail") or ""
            log_detail = detailed.get("log_detail") or detail
            elapsed = detailed.get("elapsed") or 0.0
            below_threshold = bool(detailed.get("below_threshold"))
            error = detailed.get("error") or ""

            # A Cancel discards the capture: no transcript reaches the chat
            # pipeline, even though the recorder exited with its own code.
            if detailed.get("cancelled"):
                _log_voice_listen_outcome(
                    "cancelled", settings, elapsed=elapsed,
                    exit_code=exit_code or "-", detail=log_detail,
                    transcript_len=0,
                )
                _listen_json({
                    "ok": True,
                    "transcript": "",
                    "cancelled": True,
                    "detail": "cancelled; nothing was sent",
                })
                return

            # Map the recorder's exit codes to plain-language errors. A failed
            # capture is never silently reported as an empty success.
            if exit_code == 3 or (error and "microphone" in error.lower()):
                reason = _voice_reason(log_detail or detail)
                _log_voice_listen_outcome(
                    "error", settings, elapsed=elapsed, exit_code=3,
                    detail=log_detail, transcript_len=0,
                )
                _listen_json({
                    "ok": False,
                    "error": f"Microphone error (exit 3): {reason}",
                    "detail": detail,
                })
                return
            if exit_code == 2:
                reason = _voice_reason(log_detail or detail)
                _log_voice_listen_outcome(
                    "error", settings, elapsed=elapsed, exit_code=2,
                    detail=log_detail, transcript_len=0,
                )
                _listen_json({
                    "ok": False,
                    "error": f"Whisper sidecar problem (exit 2): {reason}",
                    "detail": detail,
                })
                return
            if error or exit_code not in (None, 0):
                reason = error or _voice_reason(log_detail or detail)
                _log_voice_listen_outcome(
                    "error", settings, elapsed=elapsed,
                    exit_code=exit_code or "-", detail=log_detail,
                    transcript_len=0,
                )
                _listen_json({
                    "ok": False,
                    "error": f"Voice capture failed (exit {exit_code}): {reason}",
                    "detail": detail,
                })
                return

            # Reject a stuck ASR turn at the mic boundary too, so a suspect
            # transcript never reaches send()/chat from the voice button. The
            # /api/chat guard stays in place for typed input.
            if _is_suspect_transcript(transcript):
                _log_suspect_transcript(len(transcript))
                _listen_json({
                    "ok": False,
                    "suspect": True,
                    "transcript": "",
                    "reply": SUSPECT_TRANSCRIPT_MESSAGE,
                    "hint": SUSPECT_TRANSCRIPT_MESSAGE,
                    "detail": transcript[:200],
                })
                return

            if not transcript:
                hint = _voice_empty_hint(settings, level_payload, below_threshold)
                _log_voice_listen_outcome(
                    "empty", settings, elapsed=elapsed, exit_code=0,
                    detail=log_detail, transcript_len=0,
                )
                payload = {"ok": True, "transcript": "", "detail": detail}
                if hint:
                    payload["hint"] = hint
                _listen_json(payload)
                return

            _log_voice_listen_outcome(
                "transcript", settings, elapsed=elapsed, exit_code=0,
                detail=log_detail, transcript_len=len(transcript),
            )
            payload = {"ok": True, "transcript": transcript}
            if detail:
                payload["detail"] = detail
            if below_threshold:
                payload["hint"] = _voice_below_threshold_hint(settings, level_payload)
            _listen_json(payload)
            return

        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        """Log HTTP access: method, path, status. Never logs sensitive data."""
        try:
            msg = fmt % args if args else fmt
        except Exception:
            msg = str(fmt)
        logger.info("%s %s", self.address_string(), msg)


def _reinit_alan(handler):
    """Close and rebuild Alan so config changes take effect. Returns (ok, err).

    Safe replacement protocol:
    1. Hold _alan_lock to block new Alan-dependent operations.
    2. Construct the new Alan instance while the old one is still available.
    3. Only close the old instance after the new one is successfully initialized.
    4. Publish the new instance atomically (handler.alan and NeonHandler.alan).
    5. On failure, the existing working instance remains available.
    """
    with _alan_lock:
        try:
            from alan.assistant import Alan

            # Build new Alan first while old one is still available.
            new_alan = Alan()
            try:
                new_alan.start_scheduler()
            except Exception:
                pass

            # Close old Alan only after new one is ready.
            old_alan = handler.alan
            if old_alan is not None:
                try:
                    old_alan.close()
                except Exception:
                    pass

            # Publish atomically.
            handler.alan = new_alan
            NeonHandler.alan = new_alan
            return True, ""
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"


def start_server(alan, port=PORT):
    """Start the HTTP server on localhost:port.

    Raises OSError if the port cannot be bound, with a clear message.
    The caller is responsible for presenting the error to the user.
    Returns (httpd, actual_port) where actual_port is the port actually
    bound (relevant when port=0 requests an ephemeral port).
    """
    NeonHandler.alan = alan
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), NeonHandler)
    except OSError as exc:
        logger.error(
            "Failed to bind HTTP server on 127.0.0.1:%s: %s", port, exc
        )
        raise
    # One token for this launch, carried on the server object (not the handler
    # class) so parallel servers and direct-construction tests do not share or
    # inherit it. The served page is given it by _TOKEN_BOOTSTRAP; /api/*
    # refuses anything else. ALAN_NEON_TOKEN lets a launcher pin a value.
    httpd.alan_token = os.environ.get("ALAN_NEON_TOKEN") or secrets.token_urlsafe(32)
    actual_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    # Verify the thread is alive.
    if not thread.is_alive():
        httpd.shutdown()
        httpd.server_close()
        raise RuntimeError(f"HTTP server thread for port {actual_port} did not start")
    logger.info("HTTP server listening on 127.0.0.1:%s (pid=%s)", actual_port, os.getpid())
    return httpd, actual_port
