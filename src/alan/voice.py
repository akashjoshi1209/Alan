"""Voice: talk to Alan instead of typing, and hear the answer back.

Alan does not transcribe anything itself. [whisper-flow](https://github.com/
dimastatz/whisper-flow) runs as a sidecar in its own environment
(``env\\whisper\\python``, like cognee and browser -- ADR-003's rule, applied
again), and the push-to-talk client in ``src\\whisper_recorder.py`` runs under
*that* interpreter because PyAudio and the websocket client have no business in
the main environment.

The transcript comes back on stdout and is handed to exactly the pipeline a
typed ``ask`` uses, so a spoken request gets the same memory, the same
permission gate and the same verified reporting as a typed one. Voice raises no
capability: the transcript is plain text, and an agent still cannot approve
itself.

Speaking is the mirror image and the same rule. A TTS sidecar serves from
``env\\tts\\python`` on 8182; ``say()`` posts the reply and plays what comes
back. Which engine answers is ``scripts\\tts-serve.ps1``'s choice and unknown to
this module -- Piper (the default; CPU-fast, ``src\\tts_server_piper.py``) or
OmniVoice (GPU-class, ``src\\tts_server.py``). The two halves have separate
switches because they cost differently -- whisper is a resident 150 MB, TTS is
tens of MB (Piper) to ~2.5 GB (OmniVoice) -- so an operator on a 4 GB machine
can keep the microphone and give up the voice.

Nothing here may break a turn. Speech output is decoration over an answer that
has already been rendered, so ``say()`` returns a reason rather than raising:
a sidecar that is down costs the spoken reply and never the answer itself.

Layout, following the browser sidecar:

* ``whisper_recorder.py`` lives beside ``src\\alan`` (not inside it) because it
  is executed by the sidecar interpreter, which deliberately cannot import Alan.
* ``tts_server.py`` is the same shape in the other direction: a server, run by
  the TTS interpreter, that needs OmniVoice and the standard library and
  nothing from Alan.
* this module holds Alan's own logic -- is the sidecar up, is the client
  installed, run it and collect the transcript, post the reply and play it --
  and is unit-testable without a microphone, a model or a running server.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from array import array
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .audio_engine import AudioEngine
from .config import HOME, VoiceSettings
from .interfaces.types import redact

#: The pinned sidecar source (git-ignored; restored by a clone + setup).
VENDOR = HOME / "vendor" / "whisper-flow"
#: The sidecar interpreter. Voice needs it; nothing else in Alan does.
RECORDER_PY = HOME / "env" / "whisper" / "python" / "python.exe"
#: The push-to-talk client. Standalone on purpose: see this module's docstring.
RECORDER = HOME / "src" / "whisper_recorder.py"
#: The wire protocol the client speaks (docs/protocol.md in the vendor clone).
PROTOCOL_VERSION = 1
#: Mirrors ``EXIT_CANCELLED`` in src/whisper_recorder.py. Kept local because the
#: recorder deliberately runs under a different interpreter and cannot be
#: imported here.
RECORDER_EXIT_CANCELLED = 4
#: TTS has its own version counter. Sharing one with the microphone would mean
#: a bump for either half silently invalidated the other's compatibility check.
TTS_PROTOCOL_VERSION = 1
#: The pinned TTS source (git-ignored, same rule as VENDOR above).
TTS_VENDOR = HOME / "vendor" / "OmniVoice"
#: The TTS sidecar interpreter, and the server it runs. Neither can import
#: Alan -- the ``._pth`` src hook is stripped at setup -- so both are executed
#: as files rather than imported as modules.
TTS_PY = HOME / "env" / "tts" / "python" / "python.exe"
TTS_SERVER = HOME / "src" / "tts_server.py"

logger = logging.getLogger("alan.voice")

#: Radius of the Lanczos window, in *source* samples, used by the TTS
#: sample-rate converter.  16 taps per side give useful stop-band rejection
#: for 22.05 kHz -> 16 kHz without pulling DSP into the main environment.
_RESAMPLE_RADIUS = 16


def ws_url(settings: VoiceSettings) -> str:
    """/ws for the configured sidecar address."""
    base_url = _sidecar_url(settings.base_url, "/ws")
    return base_url.replace("http://", "ws://", 1).replace(
        "https://", "wss://", 1
    )


def _sidecar_url(base_url: str, endpoint: str) -> str:
    """Build an endpoint URL, refusing non-web schemes before any I/O."""
    parsed = urlsplit(base_url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("sidecar address must be an http(s) URL with a host")
    return base_url.rstrip("/") + endpoint


def _sidecar_listening(base_url: str) -> bool:
    """Is anything accepting connections at ``base_url``'s host:port?

    A plain, deliberately short TCP connect. A closed loopback port is dropped
    by the Windows firewall rather than refused, so an HTTP request against it
    waits out a ~2 s SYN retransmit before it can fail -- and speech output is
    attempted on *every* reply while ``tts_enabled`` is on, which added two
    seconds to every answer whenever the sidecar was simply not running. The
    connect answers the same question first, in a quarter second; the real
    request below still handles a port that closes in between.
    """
    from .sidecars import listening_on

    parts = urlsplit(base_url or "")
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return listening_on(host, port)


def ready(settings: VoiceSettings) -> tuple[bool, str]:
    """Ask the sidecar whether it is up and speaks the protocol we speak.

    ``/ready`` reports ``protocol_version``; a client that ignores it and a
    server that changed the wire format fail in ways that look like silence or
    like garbage text, which is far worse than refusing to start.
    """
    try:
        url = _sidecar_url(settings.base_url, "/ready")
    except ValueError as exc:
        return False, str(exc)
    if not _sidecar_listening(settings.base_url):
        return False, f"not reachable at {url} (nothing is listening)"
    try:
        # _sidecar_url restricts this request to HTTP(S).
        with urlopen(url, timeout=settings.timeout) as response:  # nosec B310
            payload = json.loads(response.read().decode("utf-8"))
    except (URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return False, f"not reachable at {url} ({reason})"

    version = payload.get("protocol_version")
    if version != PROTOCOL_VERSION:
        return False, (
            f"speaks protocol v{version}, Alan speaks v{PROTOCOL_VERSION} "
            "-- update the older side"
        )
    models = payload.get("models") or []
    if settings.model and models and settings.model not in models:
        return False, f"model {settings.model!r} not loaded; the sidecar has {models}"
    return True, f"ready on {url} (whisper {settings.model}, protocol v{version})"


def recorder_available() -> tuple[bool, str]:
    """Is the push-to-talk client installed? Checked before opening the mic."""
    if not RECORDER_PY.is_file():
        return False, (
            f"the sidecar interpreter is missing ({RECORDER_PY}) - "
            "restore env\\whisper\\python before running "
            "scripts\\whisper-serve.ps1"
        )
    if not RECORDER.is_file():
        return False, f"the recorder is missing ({RECORDER})"
    if not VENDOR.is_dir():
        return False, (
            f"the pinned source is missing ({VENDOR}) - clone it with "
            "git clone https://github.com/dimastatz/whisper-flow.git vendor\\whisper-flow"
        )
    return True, "installed"


def recorder_command(
    settings: VoiceSettings,
    *,
    max_seconds: float | None = None,
    no_speech_seconds: float | None = None,
    control_path: str = "",
    continuous: bool = False,
) -> list[str]:
    """argv for the push-to-talk client, built from settings.

    Assembled here rather than in PowerShell so the settings file is the single
    place a voice request is shaped, and so tests can assert the exact command
    without a microphone. The optional overrides are Neon-only: the CLI and the
    audio engine keep the settings-file timings. ``continuous`` opens the
    long-lived hands-free session instead of recording one utterance.
    """
    seconds = settings.max_seconds if max_seconds is None else max_seconds
    command = [
        str(RECORDER_PY),
        str(RECORDER),
        "--url", ws_url(settings),
        "--model", settings.model,
        "--silence-ms", str(settings.silence_ms),
        "--max-seconds", str(seconds),
        "--threshold", str(settings.threshold),
        # Always sent, including the -1 default: an omitted flag and an
        # explicit -1 mean the same thing to the client, but spelling it out
        # keeps the command a complete record of the request that was made,
        # which is what the doctor and the tests both read.
        "--device", str(settings.device),
    ]
    # The persisted device name is resolved to an index inside the recorder;
    # spelling it out here keeps the command a complete record of the request.
    if getattr(settings, "input_device", ""):
        command += ["--device-name", settings.input_device]
    if continuous:
        command.append("--continuous")
    if no_speech_seconds is not None:
        command += ["--no-speech-seconds", str(no_speech_seconds)]
    if control_path:
        command += ["--control-file", str(control_path)]
    # Only sent when set: the protocol spells auto-detect as the *absence* of
    # the language field, and "" is rejected as an unknown language. So an
    # empty setting must not become "--language ''".
    if settings.language:
        command += ["--language", settings.language]
    if settings.prompt:
        command += ["--prompt", settings.prompt]
    # The API key is deliberately NOT in argv: every process on this machine
    # can read a command line. listen_via_recorder passes it via WF_API_KEY.
    # Calibration seconds: the recorder samples ambient audio before enabling
    # VAD, so it sets thresholds above the measured noise floor.
    if getattr(settings, "calibrate_seconds", 0.0) > 0:
        command += ["--calibrate-seconds", str(settings.calibrate_seconds)]
    return command


def list_input_devices(
    *,
    popen: Callable[..., "subprocess.Popen[str]"] = subprocess.Popen,
) -> tuple[bool, list[dict], str]:
    """Enumerate input devices through the sidecar interpreter.

    The main .venv deliberately does not import PyAudio, so device discovery
    runs under ``env\\whisper\\python`` using the recorder's own device
    enumeration. Returns ``(ok, devices, error)`` where ``devices`` is a list
    of ``{"index": int, "name": str}``.
    """
    command = [str(RECORDER_PY), str(RECORDER), "--list-input-devices"]
    try:
        process = popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:  # pragma: no cover - environment problem
        return False, [], f"could not enumerate input devices: {redact(str(exc))}"
    try:
        stdout, stderr = process.communicate(timeout=15.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return False, [], "input device enumeration timed out"
    except OSError as exc:  # pragma: no cover - environment problem
        return False, [], f"input device enumeration failed: {redact(str(exc))}"
    if process.returncode != 0 or not stdout.strip():
        return False, [], stderr.strip() or "input device enumeration failed"
    try:
        payload = json.loads(stdout)
    except ValueError as exc:  # pragma: no cover - parser mismatch
        return False, [], f"unexpected device list output: {redact(str(exc))}"
    devices = payload.get("devices") if isinstance(payload, dict) else None
    if not isinstance(devices, list):
        return False, [], "unexpected device list output"
    return True, devices, ""


def listen(
    settings: VoiceSettings,
    *,
    engine: Optional[AudioEngine] = None,
    max_seconds: float | None = None,
) -> str:
    """Record one utterance using the Audio I/O sidecar.

    The microphone is owned by the Audio I/O sidecar; this function requests
    capture through the main AudioEngine.  Whisper remains a separate
    inference service on port 8181.

    Returns the transcript (may be empty).  Raises RuntimeError if the
    audio sidecar is unavailable so callers can distinguish "no audio" from
    "sidecar down".
    """
    if engine is None:
        raise RuntimeError(
            "audio engine is required for voice capture; "
            "no engine was provided"
        )
    return listen_via_engine(settings, engine, max_seconds=max_seconds)


#: Lines the recorder deliberately uses for diagnostics. Live partial words
#: are printed as bare indented lines, so they are kept in the UI detail but
#: never copied into a log line.
_DIAGNOSTIC_PREFIXES = (
    "listening on device",
    "whisper sidecar unreachable:",
    "the sidecar speaks protocol",
    "model ",
    "websocket-client is not installed",
    "no microphone:",
    "cannot open ",
    "aborted.",
    "sidecar connection dropped:",
    "heard nothing:",
    "that is room noise",
    "check Windows Sound settings",
    "configured input device",
)
_BELOW_THRESHOLD_RE = re.compile(
    r"loudest frame reached\s+\d+.*threshold is\s+\d+", re.IGNORECASE | re.DOTALL
)


def _stderr_text(value) -> str:
    """Normalise a captured stream to text without failing on bytes."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _stderr_tail(stderr) -> tuple[str, str]:
    """Return (UI detail, log-safe detail): bounded, trimmed, redacted."""
    text = _stderr_text(stderr)
    if not text.strip():
        return "", ""
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line][-20:]
    detail = redact("\n".join(lines)).strip()
    safe_lines = [
        line for line in detail.splitlines()
        if line.startswith(_DIAGNOSTIC_PREFIXES)
    ]
    return detail, redact("\n".join(safe_lines)).strip()


def _is_below_threshold(detail: str) -> bool:
    """Recognise the recorder's 'loudest frame vs threshold' silence report."""
    return bool(_BELOW_THRESHOLD_RE.search(detail))


_LEVEL_RE = re.compile(
    r"level:\s*peak=(-?\d+)\s+threshold=(-?\d+)\s+"
    r"speech_frames=(\d+)\s+frames=(\d+)\s+device=(-?\d+)"
    r"(?:\s+rms=(-?\d+))?(?:\s+dc=(-?\d+))?(?:\s+clipped_frames=(\d+))?",
    re.IGNORECASE,
)


def _level_payload(settings, detail: str = "") -> dict:
    """Return the recorder's mic level facts, with a settings-based fallback.

    The recorder prints one parseable line on every exit path. The signal-shape
    keys were appended later, so old and new lines both parse; when no line was
    printed at all, the configured device/threshold keep the JSON shape
    identical across all outcomes.
    """
    match = _LEVEL_RE.search(detail or "")
    if match:
        peak, threshold, speech_frames, frames, device, rms, dc, clipped = match.groups()
        return {
            "peak": int(peak),
            "threshold": int(threshold),
            "speech_frames": int(speech_frames),
            "frames": int(frames),
            "device": int(device),
            "rms": int(rms or 0),
            "dc": int(dc or 0),
            "clipped_frames": int(clipped or 0),
        }
    try:
        fallback_device = int(getattr(settings, "device", -1))
    except (TypeError, ValueError):
        fallback_device = -1
    try:
        fallback_threshold = int(getattr(settings, "threshold", 0))
    except (TypeError, ValueError):
        fallback_threshold = 0
    return {
        "peak": 0,
        "threshold": fallback_threshold,
        "speech_frames": 0,
        "frames": 0,
        "device": fallback_device,
        "rms": 0,
        "dc": 0,
        "clipped_frames": 0,
    }


def listen_detailed(
    settings: VoiceSettings,
    *,
    engine: Optional[AudioEngine] = None,
    max_seconds: float | None = None,
) -> dict:
    """Record one utterance using the Audio I/O sidecar and return bounded
    diagnostics.

    The microphone is owned by the Audio I/O sidecar; this function requests
    capture through the main AudioEngine.  Whisper remains a separate
    inference service on port 8181.

    Returns a dict with transcript, exit_code, detail, log_detail, elapsed,
    below_threshold, and error keys.
    """
    if engine is None:
        return {
            "transcript": "",
            "exit_code": None,
            "detail": "",
            "log_detail": "",
            "elapsed": 0.0,
            "below_threshold": False,
            "error": "audio engine is required for voice capture",
        }

    started = time.monotonic()
    try:
        transcript = listen_via_engine(settings, engine, max_seconds=max_seconds)
    except Exception as exc:  # noqa: BLE001
        return {
            "transcript": "",
            "exit_code": None,
            "detail": "",
            "log_detail": "",
            "elapsed": time.monotonic() - started,
            "below_threshold": False,
            "error": f"voice capture failed: {redact(str(exc))}",
        }
    return {
        "transcript": transcript,
        "exit_code": 0,
        "detail": "",
        "log_detail": "",
        "elapsed": time.monotonic() - started,
        "below_threshold": not transcript,
        "error": "",
    }


def new_control_path() -> str:
    """Create the private JSON file Neon uses to signal Stop/Cancel."""
    descriptor, path = tempfile.mkstemp(prefix="alan-voice-", suffix=".json")
    os.close(descriptor)
    return path


def write_stop_request(path: str, mode: str) -> bool:
    """Write ``{"mode": "stop"|"cancel"}`` for the recorder to poll."""
    if not path or mode not in ("stop", "cancel"):
        return False
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"mode": mode}, handle)
        return True
    except OSError:
        return False


def listen_via_recorder(
    settings: VoiceSettings,
    *,
    popen: Callable[..., "subprocess.Popen[str]"] = subprocess.Popen,
    control_path: str = "",
    max_seconds: float | None = None,
    no_speech_seconds: float | None = None,
) -> dict:
    """Record one utterance with ``whisper_recorder.py`` and return diagnostics.

    This is the recorder-subprocess path used by the Neon mic button.  It runs
    ``recorder_command(settings)`` under ``env\\whisper\\python`` (ADR-003:
    PyAudio stays out of the desktop .venv) and returns the same bounded
    diagnostics shape as :func:`listen_detailed`.  No AudioEngine is required:
    the recorder owns the physical microphone for the life of the subprocess.

    ``Popen`` (rather than ``run``) keeps a live handle available so Neon can
    signal Stop/Cancel through ``control_path`` without touching the audio
    device or killing the process. Every returned dict carries a ``level``
    object with the recorder's peak/threshold/frame counts.
    """
    started = time.monotonic()
    fallback_level = _level_payload(settings)
    budget = max_seconds if max_seconds is not None else settings.max_seconds
    timeout = budget + 60.0
    command = recorder_command(
        settings,
        max_seconds=max_seconds,
        no_speech_seconds=no_speech_seconds,
        control_path=control_path,
    )
    child_env = os.environ.copy()
    if settings.api_key:
        child_env["WF_API_KEY"] = settings.api_key
    try:
        process = popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
        )
    except OSError as exc:
        return {
            "transcript": "",
            "exit_code": None,
            "detail": "",
            "log_detail": "",
            "elapsed": time.monotonic() - started,
            "below_threshold": False,
            "cancelled": False,
            "level": fallback_level,
            "error": f"could not run the voice client: {redact(str(exc))}",
        }

    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        return {
            "transcript": "",
            "exit_code": None,
            "detail": "",
            "log_detail": "",
            "elapsed": time.monotonic() - started,
            "below_threshold": False,
            "cancelled": False,
            "level": fallback_level,
            "error": (
                f"voice capture timed out after {timeout:.0f}s - the sidecar "
                "may still be loading its model; see data\\logs\\whisper"
            ),
        }
    except OSError as exc:
        return {
            "transcript": "",
            "exit_code": None,
            "detail": "",
            "log_detail": "",
            "elapsed": time.monotonic() - started,
            "below_threshold": False,
            "cancelled": False,
            "level": fallback_level,
            "error": f"voice capture failed: {redact(str(exc))}",
        }

    detail, log_detail = _stderr_tail(stderr)
    level = _level_payload(settings, detail)
    level_line_present = bool(_LEVEL_RE.search(detail))
    cancelled = process.returncode == RECORDER_EXIT_CANCELLED
    transcript = "" if cancelled else (stdout or "").strip()
    return {
        "transcript": transcript,
        "exit_code": process.returncode,
        "detail": detail,
        "log_detail": log_detail,
        "elapsed": time.monotonic() - started,
        # An empty transcript is not proof of silence: a full-scale or noisy
        # recording can also fail to produce words. Only the recorder's own
        # silence report counts as below-threshold.
        "below_threshold": not cancelled and (
            _is_below_threshold(detail)
            or (level_line_present and level["speech_frames"] == 0)
        ),
        "cancelled": cancelled,
        "level": level,
        "error": "",
    }


def stt_final_text(messages: Sequence[dict]) -> str:
    """Assemble a transcript from final Whisper results only.

    Partials are non-monotonic: each replaces the previous one and carries the
    committed prefix, so appending them duplicates words. Finals are disjoint
    segments and are the only safe source for the returned transcript.
    """
    finals: list[str] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("is_partial"):
            continue
        text = str((message.get("data") or {}).get("text", "")).strip()
        if text:
            finals.append(text)
    return " ".join(finals)


def stt_drain_timeout(model: str) -> float:
    """Final-result deadline for the configured Whisper model.

    ``small.pt`` was measured at ~12.8 s to finalise 4 s of speech. A single
    five-second deadline silently threw that result away.
    """
    name = str(model).lower()
    if any(tag in name for tag in ("small", "medium", "large", "distil")):
        return 25.0
    return 10.0


def _whisper_transport(
    settings: VoiceSettings,
    engine: AudioEngine,
    *,
    runner: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
    max_seconds: float | None = None,
) -> str:
    """Capture microphone audio via AudioEngine and stream it to the whisper sidecar.

    Captured PCM frames arrive from the Audio I/O sidecar through the engine's
    bounded capture buffer.  Each frame is forwarded over the existing Whisper
    WebSocket protocol (start / audio / flush / stop) to the whisper inference
    sidecar on port 8181.  The whisper sidecar remains a separate inference
    service; it never opens a physical microphone.

    Protocol frames sent over WebSocket:
      * start (JSON)     -- before any audio, with model name
      * audio (binary)   -- 16 kHz mono int16 PCM, 1024 samples per frame
      * flush (JSON)     -- signals end of audio
      * stop (JSON)      -- tells the server to finalise and close

    Returns the final transcript (may be empty).
    """
    from .audio_ws_client import WebSocketClient, WebSocketError

    url = ws_url(settings)
    header = [f"X-Api-Key: {settings.api_key}"] if settings.api_key else []

    last_partial = ""
    stop_evt = threading.Event()
    finals: list[dict] = []

    results_lock = threading.Lock()
    results: list[dict] = []

    def on_message(data: bytes, is_binary: bool) -> None:
        nonlocal last_partial
        if not is_binary:
            try:
                payload = json.loads(data.decode("utf-8"))
            except ValueError:
                return
            if payload.get("is_partial"):
                text = str((payload.get("data") or {}).get("text", "")).strip()
                if text and text != last_partial:
                    last_partial = text
                    print(f"\r  {text:<60}", end="", file=sys.stderr, flush=True)
            else:
                # Keep the result object: stt_final_text() is the single place
                # that decides what counts as a committed word.
                with results_lock:
                    results.append(payload)

    def on_close() -> None:
        stop_evt.set()

    ws = WebSocketClient(
        url,
        on_message=on_message,
        on_close=on_close,
        timeout=10.0,
        headers=header,
    )

    try:
        ws.connect()
    except (OSError, WebSocketError) as exc:
        raise RuntimeError(f"whisper WebSocket failed to connect: {exc}")

    try:
        # Send the start frame. Auto-detect is the *absence* of language and
        # the vocabulary hint is optional; empty strings are rejected by the
        # sidecar, so neither is sent when blank.
        start: dict = {"type": "start", "model": settings.model}
        if settings.language:
            start["language"] = settings.language
        if getattr(settings, "prompt", ""):
            start["prompt"] = settings.prompt
        ws.send_text(json.dumps(start))

        # Capture and forward mic frames until silence or max seconds.
        frame_ms = 1000.0 * engine._frames_per_buffer / engine._sample_rate
        silent_ms = 0.0
        speech_seen = False
        loudest = 0
        started = time.monotonic()
        max_s = max_seconds if max_seconds is not None else settings.max_seconds
        no_speech_s = float(getattr(settings, "no_speech_seconds", 0.0) or 0.0)

        while not stop_evt.is_set() and (time.monotonic() - started) < max_s:
            frame = engine.get_mic_capture_frame(timeout=0.1)
            if frame is None:
                if no_speech_s and not speech_seen and (time.monotonic() - started) >= no_speech_s:
                    break
                continue

            # The wire format is fixed: 16 kHz mono int16 PCM. Sending anything
            # else produces garbage transcription rather than a clear error.
            if (
                frame.sample_rate != 16000
                or frame.channels != 1
                or frame.sample_width != 2
                or not frame.data
                or len(frame.data) % 2
            ):
                continue

            samples = array("h")
            samples.frombytes(frame.data)
            peak = max((abs(v) for v in samples), default=0)
            loudest = max(loudest, peak)

            if peak >= settings.threshold:
                speech_seen = True
                silent_ms = 0.0
            elif speech_seen:
                silent_ms += frame_ms

            if speech_seen and silent_ms >= settings.silence_ms:
                break
            if no_speech_s and not speech_seen and (time.monotonic() - started) >= no_speech_s:
                break

            try:
                ws.send_binary(frame.data)
            except (OSError, WebSocketError):
                break

        # Flush and stop.
        try:
            ws.send_text(json.dumps({"type": "flush"}))
            ws.send_text(json.dumps({"type": "stop"}))
        except (OSError, WebSocketError):
            pass

        # Drain final results. Deadline scales with the model: small.pt needed
        # ~12.8 s in this installation, so a fixed 5 s budget lost the answer.
        deadline = time.monotonic() + stt_drain_timeout(settings.model)
        while time.monotonic() < deadline and not stop_evt.is_set():
            with results_lock:
                pending = list(results)
                results.clear()
            finals.extend(pending)
            if finals:
                # A final can land after the last one; give the server a short
                # grace period, but do not wait the whole model budget again.
                grace_deadline = time.monotonic() + 1.0
                while time.monotonic() < grace_deadline and not stop_evt.is_set():
                    with results_lock:
                        more = list(results)
                        results.clear()
                    finals.extend(more)
                    time.sleep(0.05)
                break
            time.sleep(0.1)

    finally:
        stop_evt.set()
        try:
            ws.close()
        except (OSError, WebSocketError):
            pass

    transcript = stt_final_text(finals)
    if transcript:
        print(transcript)
    elif not speech_seen:
        print(
            f"heard nothing: the loudest frame reached {loudest}, "
            f"and the threshold is {settings.threshold}",
            file=sys.stderr,
        )
    return transcript


def listen_via_engine(
    settings: VoiceSettings,
    engine: AudioEngine,
    *,
    runner: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
    max_seconds: float | None = None,
) -> str:
    """Record one utterance using AudioEngine-owned microphone capture.

    The microphone is opened and owned by *engine* through the Audio I/O
    sidecar.  Captured PCM frames are retrieved from the engine's bounded
    capture buffer and streamed to the whisper WebSocket sidecar for
    transcription.  Whisper remains a separate inference service.

    Returns the transcript (may be empty).  Never raises -- failures return
    an empty transcript with a diagnostic printed to stderr.
    """
    try:
        # Reserve the mic through the engine.
        if not engine.reserve_mic(threading.get_ident(), require_sidecar=True):
            print("microphone is in use — try again", file=sys.stderr)
            return ""

        try:
            transcript = _whisper_transport(settings, engine, runner=runner,
                                            max_seconds=max_seconds)
        finally:
            engine.release_mic(threading.get_ident())
        return transcript
    except Exception as exc:  # noqa: BLE001
        print(f"voice capture via engine failed: {exc}", file=sys.stderr)
        return ""


def tts_ready(settings: VoiceSettings) -> tuple[bool, str]:
    """Is the *speech output* sidecar up? Kept apart from :func:`ready`, which
    is the microphone's.

    Same reason for checking ``protocol_version`` here: a client that ignores
    it and a server that changed the wire format fail as silence or as a
    screech of malformed audio, which is worse than a refusal to start.
    """
    try:
        url = _sidecar_url(settings.tts_base_url, "/ready")
    except ValueError as exc:
        return False, str(exc)
    if not _sidecar_listening(settings.tts_base_url):
        return False, f"not reachable at {url} (nothing is listening)"
    try:
        # _sidecar_url restricts this request to HTTP(S).
        with urlopen(url, timeout=settings.timeout) as response:  # nosec B310
            payload = json.loads(response.read().decode("utf-8"))
    except (URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return False, f"not reachable at {url} ({reason})"

    version = payload.get("protocol_version")
    if version != TTS_PROTOCOL_VERSION:
        return False, (
            f"speaks protocol v{version}, Alan speaks v{TTS_PROTOCOL_VERSION} "
            "-- update the older side"
        )
    # Up but broken is a different state from not up, and the distinction is
    # the whole reason /ready reports load_error instead of dying: one says
    # "start it", the other says "look at the log".
    if payload.get("load_error"):
        return False, f"model failed to load: {payload['load_error']}"

    loaded = "resident" if payload.get("model_loaded") else "not loaded yet"
    return True, (
        f"ready on {url} (model {payload.get('model')}, {payload.get('dtype')}, "
        f"{loaded}, protocol v{version})"
    )


#: Block-then-inline code, headers, list markers, links, emphasis and tables --
#: the syntax a model writes and a speaker cannot say. Ordered deliberately:
#: fences first so their contents are never rewritten by a later rule, list
#: markers before emphasis so ``* item`` is not mistaken for italics, and
#: emphasis before links so ``**[x](y)**`` unwraps in the right direction.
#:
#: ``MULTILINE`` anchors ``^``/``$`` to line starts, which is what makes the
#: heading and list rules behave; ``DOTALL`` is what lets the fence rule
#: actually span a multi-line block. Each pattern is applied to prose that
#: merely *contains* markup, so every rule is anchored or character-classed to
#: leave ordinary punctuation alone.
_MD_SPEECH_RULES: tuple[tuple[str, str], ...] = (
    (r"```.*?```", " "),                          # fenced code, spans lines
    (r"`([^`]*)`", r"\1"),                        # inline code
    (r"^#{1,6}\s*", ""),                          # ATX heading marks
    (r"^\s*[-*+]\s+", "  "),                      # bullet -> a breath
    (r"^\s*\d+\.\s+", "  "),                      # numbered -> a breath
    (r"^\s*[|>]\s*", ""),                         # table/quote gutters
    (r"\*\*\*([^*]+)\*\*\*", r"\1"),
    (r"\*\*([^*]+)\*\*", r"\1"),
    (r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1"),
    (r"__([^_]+)__", r"\1"),
    (r"\[([^\]]+)\]\([^)]*\)", r"\1"),            # [text](url) -> text
    (r"\|", " "),                                 # table cells
    (r"^---+$", " "),                             # horizontal rules
)
_MD_FLAGS = re.MULTILINE | re.DOTALL


def for_speech(text: str) -> str:
    """Strip markdown so the reply can be *said* rather than recited.

    Reads back to a listener as the answer, not as "hash hash heading asterisk
    asterisk". Exposed rather than folded into ``say()`` because it is the
    fiddly half and belongs under its own tests: synthesis is one HTTP call,
    this is the part that can quietly ruin every spoken reply.
    """
    cleaned = text or ""
    for pattern, replacement in _MD_SPEECH_RULES:
        cleaned = re.sub(pattern, replacement, cleaned, flags=_MD_FLAGS)
    # Collapse the runs of whitespace the rules above leave behind.  The cap on
    # utterance length is enforced by the sidecar itself (piper MAX_CHARS); if a
    # reply exceeds it, say() splits into sentence-sized chunks and plays them
    # sequentially instead of silently truncating.
    return re.sub(r"\s+", " ", cleaned).strip()


#: Hard cap on a single synthesis request to the TTS sidecar.  Piper's default
#: MAX_CHARS is 1200 and it is configurable via TTS_MAX_CHARS.  Alan keeps this
#: ceiling so a single POST never exceeds what the sidecar will accept; longer
#: replies are split into sentence-sized chunks and played sequentially.
MAX_SPEECH_CHARS = 1200


def _split_into_chunks(text: str, max_chars: int = MAX_SPEECH_CHARS) -> list[str]:
    """Split *text* into chunks of at most *max_chars*, preserving sentences.

    Sentences are split on terminal punctuation followed by whitespace.  A
    single sentence longer than *max_chars* is further split on word boundaries.
    Empty input yields an empty list.
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []

    def _flush(buf: list[str]) -> None:
        sentence = " ".join(buf).strip()
        if sentence:
            chunks.append(sentence)
        buf.clear()

    # Split on sentence boundaries (. ? !) followed by whitespace.
    sentence_buf: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        sentence = sentence.strip()
        if not sentence:
            continue
        if len(sentence) > max_chars:
            # Flush what we have, then split the long sentence by words,
            # splitting any word longer than max_chars by character.
            _flush(sentence_buf)
            word_buf: list[str] = []
            for word in sentence.split():
                if len(word) > max_chars:
                    # Flush accumulated words, then split this word by char.
                    _flush(word_buf)
                    for i in range(0, len(word), max_chars):
                        chunks.append(word[i : i + max_chars])
                elif word_buf and len(" ".join(word_buf)) + 1 + len(word) > max_chars:
                    _flush(word_buf)
                    word_buf.append(word)
                else:
                    word_buf.append(word)
            _flush(word_buf)
        elif sentence_buf and len(" ".join(sentence_buf)) + 1 + len(sentence) > max_chars:
            _flush(sentence_buf)
            sentence_buf.append(sentence)
        else:
            sentence_buf.append(sentence)
    _flush(sentence_buf)
    return chunks


def _say_one_chunk(
    settings: VoiceSettings,
    text: str,
    *,
    synthesizer: Callable[[VoiceSettings, str], bytes] | None = None,
    player: Callable[[bytes], None] | None = None,
    engine: Optional[AudioEngine] = None,
) -> tuple[bool, str]:
    """Synthesize and play one chunk (already under MAX_SPEECH_CHARS).

    Returns ``(spoken, note)``.  Never raises -- failures cost the sound, never
    the turn.
    """
    synthesize = synthesizer or _synthesize
    play = player or _play

    started = time.perf_counter()
    try:
        wav = synthesize(settings, text)
    except Exception as exc:  # noqa: BLE001
        reason = getattr(exc, "reason", exc)
        return False, (
            f"synthesis failed at {settings.tts_base_url} ({reason}) - "
            "start it with scripts\\tts-serve.ps1; the answer above stands"
        )
    elapsed = time.perf_counter() - started
    if not wav:
        return False, "sidecar returned no audio"

    shortened = " (answer shortened to fit)" if len(text) >= MAX_SPEECH_CHARS else ""

    if not settings.tts_play:
        return True, (
            f"synthesized {len(wav)} bytes in {elapsed:.1f}s"
            f"{shortened} (\\[voice] tts_play = false)"
        )

    try:
        # Pass engine to the player only if it is the default _play;
        # custom players may not accept an engine parameter.
        if play is _play and engine is not None:
            play(wav, engine=engine)
        else:
            play(wav)
    except Exception as exc:  # noqa: BLE001
        return False, f"audio came back but could not be played: {exc}"
    return True, f"said {len(wav)} bytes in {elapsed:.1f}s{shortened}"


def _synthesize(settings: VoiceSettings, text: str) -> bytes:
    """POST the text to the sidecar and return the WAV bytes."""
    url = _sidecar_url(settings.tts_base_url, "/synthesize")
    # Fail in a quarter second when nothing is listening, rather than waiting
    # out a SYN retransmit -- see :func:`_sidecar_listening`. Reached on every
    # reply while ``tts_enabled`` is on, so this two-second saving is the one
    # the operator actually feels when the sidecar is simply not running.
    if not _sidecar_listening(settings.tts_base_url):
        raise OSError(f"nothing is listening on {settings.tts_base_url}")
    body = json.dumps({"text": text, "instruct": settings.tts_instruct or None})
    request = Request(
        url,
        data=body.encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # _sidecar_url restricts this request to HTTP(S).
    with urlopen(request, timeout=settings.tts_timeout) as response:  # nosec B310
        return response.read()


def _sinc(x: float) -> float:
    """Normalised sinc, with the removable singularity filled in."""
    if x == 0.0:
        return 1.0
    return math.sin(math.pi * x) / (math.pi * x)


def _playback_rate(engine: object, default: int) -> int:
    """Return the speaker rate negotiated for ``engine``.

    Loose mocks and partially built engines can expose an auto-created
    ``_playback_sample_rate`` attribute that is not a number.  Only a real
    numeric override wins; otherwise the capture rate (or the WAV's own rate)
    is the safe fallback.
    """
    rate = getattr(engine, "_playback_sample_rate", None)
    if not isinstance(rate, int) or isinstance(rate, bool):
        rate = getattr(engine, "_sample_rate", None)
    if not isinstance(rate, int) or isinstance(rate, bool):
        return int(default)
    return rate


def _resample_pcm(
    pcm: bytes,
    *,
    source_rate: int,
    target_rate: int,
    channels: int,
    sample_width: int,
) -> bytes:
    """Band-limited sample-rate conversion for signed 16-bit PCM.

    The Audio I/O sidecar opens its speaker stream at the negotiated rate and
    plays the bytes it is sent verbatim; it never resamples.  Production opens
    that stream at Piper's native 22.05 kHz, so no conversion is needed there;
    a genuinely different rate must still be corrected here or speech plays
    slow and low-pitched.

    A windowed-sinc (Lanczos) polyphase filter is used: the cutoff is scaled
    by ``target/source`` when downsampling so frequencies above the target
    Nyquist are attenuated instead of aliasing into the speech band.  The
    per-tap weights are precomputed once for the rational rate cycle and
    normalised, which preserves both amplitude and DC and avoids cumulative
    float drift.  Only the standard library is used: NumPy is installed in
    ``.venv`` but is not a declared dependency of Alan's main environment.
    """
    if not pcm:
        return b""
    if source_rate <= 0 or target_rate <= 0:
        raise ValueError(f"invalid sample rates: {source_rate} -> {target_rate}")
    if channels <= 0:
        raise ValueError(f"invalid channel count: {channels}")
    if sample_width != 2:
        raise ValueError(
            f"unsupported PCM sample width {sample_width}; sidecar requires 16-bit"
        )
    if source_rate == target_rate:
        return pcm

    frame_bytes = sample_width * channels
    if len(pcm) % frame_bytes:
        raise ValueError(
            f"truncated PCM frame: {len(pcm)} bytes is not a multiple of "
            f"{frame_bytes}"
        )

    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    source_frames = len(samples) // channels

    divisor = math.gcd(source_rate, target_rate)
    step_num = source_rate // divisor
    step_den = target_rate // divisor
    cutoff = min(1.0, step_den / step_num)

    # The fractional position of output frame i is i*step_num/step_den; it
    # repeats every step_den frames, so one table serves the whole clip.
    phases: list[list[tuple[int, float]]] = []
    for phase in range(step_den):
        center = phase * step_num / step_den
        base = math.floor(center)
        taps: list[tuple[int, float]] = []
        total = 0.0
        for offset in range(-_RESAMPLE_RADIUS, _RESAMPLE_RADIUS + 1):
            x = center - (base + offset)
            if abs(x) > _RESAMPLE_RADIUS:
                continue
            weight = cutoff * _sinc(cutoff * x) * _sinc(x / _RESAMPLE_RADIUS)
            taps.append((offset, weight))
            total += weight
        phases.append([(o, w / total) for o, w in taps] if abs(total) > 1e-12 else [])

    target_frames = (source_frames * target_rate + source_rate // 2) // source_rate
    resampled = array("h", [0]) * (target_frames * channels)
    last = source_frames - 1
    for index in range(target_frames):
        base, phase = divmod(index * step_num, step_den)
        taps = phases[phase]
        for channel in range(channels):
            value = 0.0
            for offset, weight in taps:
                source_index = base + offset
                if source_index < 0:
                    source_index = 0
                elif source_index > last:
                    source_index = last
                value += weight * samples[source_index * channels + channel]
            sample = int(round(value))
            if sample < -32768:
                sample = -32768
            elif sample > 32767:
                sample = 32767
            resampled[index * channels + channel] = sample

    if sys.byteorder != "little":
        resampled.byteswap()
    return resampled.tobytes()


def _play(wav: bytes, engine: Optional[AudioEngine] = None) -> None:
    """Submit WAV audio to the Audio I/O sidecar for physical playback.

    Parses the WAV container, band-limits and resamples the PCM to the
    speaker's negotiated sample rate, then submits it to the engine's output
    buffer, which the sidecar consumes through its PyAudio output stream.  The
    main process never touches a physical audio device.

    If ``engine`` is provided, the resampled payload is submitted to the
    engine's output buffer for playback through the sidecar, and the same
    bytes go to the engine's reference buffer for future AEC use.  Only raw
    PCM is submitted; WAV headers are not stored.

    Returns ``None``.  Playback failures are reported through the engine's
    diagnostics rather than raising.
    """
    if engine is None:
        # No engine: no way to play through the sidecar.  The turn stands;
        # only the sound is lost.
        return

    try:
        with BytesIO(wav) as wav_buf:
            with wave.open(wav_buf, "rb") as w:
                sample_rate = w.getframerate()
                channels = w.getnchannels()
                sample_width = w.getsampwidth()
                pcm_data = w.readframes(w.getnframes())

        # The sidecar plays raw PCM at the speaker's negotiated rate.  When that
        # is Piper's native 22.05 kHz, the bytes pass through unchanged; only a
        # genuinely different rate (e.g. a 16 kHz voice) is converted.
        target_rate = _playback_rate(engine, sample_rate)
        pcm_data = _resample_pcm(
            pcm_data,
            source_rate=sample_rate,
            target_rate=target_rate,
            channels=channels,
            sample_width=sample_width,
        )
        sample_rate = target_rate

        # Split into engine-sized frames and submit to the output buffer.
        # The sidecar's PyAudio output callback pulls from this buffer.
        frame_bytes = engine._frames_per_buffer * sample_width * channels
        chunks = [
            pcm_data[i : i + frame_bytes]
            for i in range(0, len(pcm_data), frame_bytes)
        ]
        # Anchor the AEC reference timeline once, at the start of this
        # utterance, instead of inventing a new timestamp for every chunk at
        # submission time (which describes queueing, not audible playback).
        playback_started = time.monotonic()
        engine.register_playback_start(playback_started)
        frame_seconds = (
            engine._frames_per_buffer / sample_rate if sample_rate > 0 else 0.0
        )
        for index, chunk in enumerate(chunks):
            observed = engine.get_playback_position_monotonic()
            submit_at = (
                observed
                if observed is not None
                else playback_started + index * frame_seconds
            )
            engine.submit_output_frame(
                chunk,
                sample_rate=sample_rate,
                channels=channels,
                sample_width=sample_width,
                submit_time_monotonic=submit_at,
            )

        # Also submit to the reference buffer for future AEC use. Its timeline
        # must match the audible frames above, not the moment we queued them.
        reference_time = (
            engine.get_playback_position_monotonic() or playback_started
        )
        engine.submit_frame(
            data=pcm_data,
            sample_rate=sample_rate,
            channels=channels,
            sample_width=sample_width,
            capture_time_monotonic=reference_time,
        )
    except Exception as exc:
        # Never let playback submission failure affect the turn, but keep a
        # diagnostic: silent corruption of TTS audio is hard to spot otherwise.
        logger.warning("tts playback submission failed: %s", exc)


def say(
    settings: VoiceSettings,
    text: str,
    *,
    synthesizer: Callable[[VoiceSettings, str], bytes] | None = None,
    player: Callable[[bytes], None] | None = None,
    engine: Optional[AudioEngine] = None,
) -> tuple[bool, str]:
    """Speak one reply. Returns ``(spoken, note)`` and **never raises**.

    Never raising is the contract, not a convenience. Speech output sits after
    an answer that has already been rendered to the terminal, so the only thing
    a failure can usefully do is cost the sound -- and an exception here would
    take down a completed turn to report that a speaker was unavailable.

    ``synthesizer`` and ``player`` are injectable so tests exercise the logic
    (the disabled case, the empty case, the failure path) without a sidecar, a
    model or a sound card.

    ``engine`` is an optional :class:`AudioEngine` instance. If provided, the
    synthesized PCM bytes are submitted to the engine's reference buffer for
    possible acoustic echo cancellation. Synthesis completion time is recorded
    as the capture timestamp; this is NOT the time the audio actually starts
    playing through the speaker (``winsound.PlaySound`` is synchronous and
    provides no timing callback).
    """
    if not settings.tts_enabled:
        return False, "speech output is off - \\[voice] tts_enabled = true turns it on"

    spoken = for_speech(text)
    if not spoken:
        return False, "nothing to say"

    chunks = _split_into_chunks(spoken)

    if len(chunks) == 1:
        # Single chunk -- fast path, identical to the old single-call path.
        return _say_one_chunk(
            settings, spoken, synthesizer=synthesizer, player=player, engine=engine
        )

    # Multiple chunks: synthesize and play each sequentially.  Playback is
    # synchronous (winsound.SND_FILENAME), so chunks play in order without
    # overlap.  A failure on one chunk costs that chunk's sound but does not
    # stop the rest; the note reports how many chunks made it through.
    chunks_spoken = 0
    chunks_failed = 0
    first_failure_note = ""
    last_success_note = ""
    total_started = time.perf_counter()

    for i, chunk in enumerate(chunks):
        synthesize = synthesizer or _synthesize
        play = player or _play
        try:
            wav = synthesize(settings, chunk)
        except Exception as exc:  # noqa: BLE001
            reason = getattr(exc, "reason", exc)
            chunks_failed += 1
            if not first_failure_note:
                first_failure_note = (
                    f"chunk {i + 1}/{len(chunks)} synthesis failed: {reason}; "
                    "start it with scripts\\tts-serve.ps1; the answer above stands"
                )
            continue
        if not wav:
            chunks_failed += 1
            if not first_failure_note:
                first_failure_note = f"chunk {i + 1}/{len(chunks)}: sidecar returned no audio"
            continue

        # Playback is synchronous: each chunk finishes before the next starts.
        if settings.tts_play:
            try:
                if play is _play and engine is not None:
                    play(wav, engine=engine)
                else:
                    play(wav)
            except Exception as exc:  # noqa: BLE001
                chunks_failed += 1
                if not first_failure_note:
                    first_failure_note = (
                        f"chunk {i + 1}/{len(chunks)} audio failed: {exc}"
                    )
                continue

        chunks_spoken += 1
        last_success_note = f"chunk {i + 1}/{len(chunks)} said ({len(wav)} bytes)"

    total_elapsed = time.perf_counter() - total_started

    if chunks_failed == 0:
        return (
            True,
            f"spoke {chunks_spoken} chunk(s) in {total_elapsed:.1f}s: {last_success_note}",
        )
    if chunks_spoken > 0:
        return (
            True,
            f"spoke {chunks_spoken}/{len(chunks)} chunk(s) in "
            f"{total_elapsed:.1f}s; {chunks_failed} failed: {first_failure_note}",
        )
    return (
        False,
        f"all {chunks_failed} chunk(s) failed to speak in "
        f"{total_elapsed:.1f}s; {first_failure_note}",
    )


def describe_speech(settings: VoiceSettings) -> dict:
    """One row for ``alan doctor``: the output half of voice, if it is on."""
    if not settings.tts_enabled:
        return {
            "state": "off",
            "enabled": False,
            "reachable": False,
            "note": "disabled in settings",
        }

    reachable, note = tts_ready(settings)
    if reachable:
        state, text = "ready", note
    else:
        # Enabled but not answering names the command that fixes it: a bare
        # port number sends the reader hunting through scripts.
        state = "configured"
        text = f"{note} - start it with scripts\\tts-serve.ps1"
    return {
        "state": state,
        "enabled": True,
        "reachable": reachable,
        "note": text,
    }


#: What you can say to leave voice mode without reaching for the keyboard.
#: Spoken rather than typed because the whole point of the mode is that your
#: hands are not on it -- Ctrl+C is the other way out, and it drops back to the
#: keyboard rather than ending the session.
VOICE_EXIT_PHRASES: tuple[str, ...] = (
    "stop listening",
    "stop voice mode",
    "exit voice mode",
    "voice mode off",
    "voice off",
    "quit voice mode",
    "leave voice mode",
)


def is_exit_phrase(text: str) -> bool:
    """Does this transcript mean "leave voice mode"?

    Matched against a normalized *exact* phrase rather than by equality on the
    raw string, and rather than by prefix. Normalizing is what makes it
    forgiving: Whisper renders "Stop listening." as often as not, and a command
    you have to say exactly right is one you will say wrong at the moment you
    want it most.

    Not prefix matching, though, because the cost is asymmetric. "stop listening
    to that podcast" exiting the mode is a silent, confusing failure, while
    failing to match a rephrasing costs one Ctrl+C -- which is always available
    and always works. So it errs toward staying in the mode.
    """
    normalized = re.sub(r"[^a-z ]+", " ", (text or "").lower()).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized in VOICE_EXIT_PHRASES


def mode_status(settings: VoiceSettings) -> tuple[bool, str]:
    """Whether voice mode can start, and one line saying what it will do.

    Checked before entering rather than discovered mid-sentence. A mode that
    opens onto a dead microphone reads as a broken prompt when it is really a
    sidecar nobody started, and the fix is known before the first word is
    spoken -- so the half that matters (listening) gates entry and the half
    that does not (speaking) is reported and worked around.

    Speaking being unavailable is therefore *not* a reason to refuse: a
    hands-free conversation that prints its answers is still a conversation,
    and the note says so rather than leaving the operator wondering why the
    room went quiet.
    """
    listen_ok, listen_note = ready(settings)
    if not listen_ok:
        return False, (
            f"cannot listen: {listen_note} - "
            "start it with scripts\\whisper-serve.ps1"
        )
    if not settings.tts_enabled:
        return True, (
            "listening; replies will be printed, not spoken "
            "(set \\[voice] tts_enabled = true to hear them)"
        )
    speak_ok, speak_note = tts_ready(settings)
    if speak_ok:
        return True, f"listening and speaking; {speak_note}"
    return True, f"listening; speaking unavailable: {speak_note}"


def describe(settings: VoiceSettings) -> dict:
    """One row for ``alan doctor``: configured, reachable, client installed."""
    if not settings.enabled:
        return {
            "state": "off",
            "enabled": False,
            "reachable": False,
            "client": False,
            "note": "disabled in settings",
        }

    reachable, note = ready(settings)
    client_ok, client_note = recorder_available()

    if reachable and client_ok:
        state, text = "ready", f"{note}; client installed"
    else:
        # Enabled but not working is a configuration state worth surfacing,
        # and the note has to name the fix -- a port on its own sends the
        # reader hunting.
        state = "configured"
        parts = [note] if reachable else [
            f"{note} - start it with scripts\\whisper-serve.ps1"
        ]
        if not client_ok:
            parts.append(f"client: {client_note}")
        elif reachable:
            parts.append("client installed")
        text = "; ".join(parts)

    return {
        "state": state,
        "enabled": True,
        "reachable": reachable,
        "client": client_ok,
        "note": text,
    }


def build_argv_for_tests(settings: VoiceSettings) -> Sequence[str]:
    """Alias kept deliberately thin: tests assert against ``recorder_command``."""
    return recorder_command(settings)
