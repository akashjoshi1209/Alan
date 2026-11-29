"""Push-to-talk microphone client for the whisper-flow sidecar.

This runs under the *sidecar* interpreter (``env\\whisper\\python``), never
Alan's: it needs PyAudio and the websocket client, and neither belongs in the
main environment. That is why it is a standalone script rather than a module
inside ``alan`` -- the sidecar environments deliberately cannot import Alan
(see ``scripts\\setup-cognee.ps1`` for the ``._pth`` stripping), and a script
with stdlib-only imports at module scope keeps that boundary honest.

Wire protocol (``docs/protocol.md`` in ``vendor\\whisper-flow``): binary frames
carry 16 kHz mono int16 PCM, text frames are JSON control messages
(``start`` / ``flush`` / ``stop``). Results arrive as
``{"is_partial": bool, "data": {"text": ...}, "time": ms}``.

**Partials are not monotonic** -- each one replaces the previous one for the
same segment, and committed words are prepended to every later result. So the
transcript is assembled from finals only, never by appending partials.

Output contract (what ``alan voice`` relies on):

* stdout: the final transcript, and nothing else (may be empty)
* stderr: live partials as you speak, so the operator sees their words land
* exit 0 on success, including "heard nothing"
  exit 2 when the sidecar is unreachable or speaks another protocol version
  exit 3 when there is no usable microphone
  exit 4 when a Neon Stop/Cancel request discarded the capture
"""

from __future__ import annotations

import argparse
import array
import json
import math
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Iterable, Optional

SAMPLE_RATE = 16000
CHUNK_SIZE = 1024          # 64 ms per frame at 16 kHz
PROTOCOL_VERSION = 1
CLIPPED_FRAME_PEAK = 32700

EXIT_OK = 0
EXIT_SIDECAR = 2
EXIT_MIC = 3
EXIT_CANCELLED = 4


# --------------------------------------------------------------------------
# pure helpers (importable without PyAudio, numpy or a websocket client)
# --------------------------------------------------------------------------

def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    """Command-line options. Every one of them has a server-side default too."""
    parser = argparse.ArgumentParser(
        prog="whisper_recorder",
        description="Stream the microphone to the whisper-flow sidecar and "
                    "print the final transcript on stdout.",
    )
    parser.add_argument("--url", default="ws://127.0.0.1:8181/ws", help="sidecar websocket endpoint")
    parser.add_argument("--ready", default="", help="sidecar /ready URL (default: derived from --url)")
    parser.add_argument("--model", default="tiny.en.pt", help="model name from GET /ready")
    parser.add_argument("--language", default="", help="whisper language code (en, hi, ...); empty = auto-detect, which needs a multilingual model")
    parser.add_argument("--prompt", default="", help="vocabulary hint (whisper initial_prompt)")
    parser.add_argument("--silence-ms", type=int, default=1200, help="stop after this much quiet, once speech started")
    parser.add_argument("--max-seconds", type=float, default=60.0, help="hard stop, whatever the operator does")
    parser.add_argument("--no-speech-seconds", type=float, default=0.0, help="optional Neon-only cap when no speech is ever above the threshold (0 = disabled)")
    parser.add_argument("--threshold", type=int, default=500, help="peak amplitude that counts as speech")
    parser.add_argument("--device", type=int, default=-1, help="PyAudio input device index (-1 = default)")
    parser.add_argument("--control-file", default="", help="optional JSON file holding {\"mode\": \"stop\"|\"cancel\"}")
    parser.add_argument("--continuous", action="store_true", help="keep one websocket and microphone session open, flushing each speech burst (hands-free mode)")
    return parser.parse_args(list(argv) if argv is not None else None)


def api_key_from_env() -> str:
    """Read the sidecar key from the environment, never from the argv.

    Command lines are visible to every process on the machine (and land in
    crash reports), so the recorder deliberately has no ``--api-key`` flag.
    """
    return os.environ.get("WF_API_KEY", "").strip()


def control_mode(current: str, observed: str) -> str:
    """Merge a newly observed control request into the current mode.

    Cancel always wins: the operator pressing Stop and then Cancel must not
    end up with a transcript they explicitly asked to discard.
    """
    observed = str(observed).strip().lower()
    if observed not in ("stop", "cancel"):
        return current
    if current == "cancel":
        return "cancel"
    return observed


def final_drain_timeout(model: str, override: float | None = None) -> float:
    """How long to wait for the server's final result after ``stop``.

    Measured on this machine, ``small.pt`` needed ~12.8 s to finalise 4 s of
    speech. The old fixed 5 s deadline threw that result away. A caller may
    override the value explicitly; otherwise slower models get a longer
    budget than the tiny English model.
    """
    if override is not None:
        return max(1.0, float(override))
    name = str(model).lower()
    if any(tag in name for tag in ("small", "medium", "large", "distil")):
        return 25.0
    return 10.0


def is_speech(peak: int, rms: float, dc: float, threshold: int) -> bool:
    """A sustained signal, not a transient spike or a DC-offset device.

    A full-scale sample in one frame is not speech: a stuck or misbiased input
    produces exactly that shape while carrying no intelligible audio. RMS is
    the sustained component; the DC term rejects a device whose signal sits
    far away from the centre line.
    """
    if peak < max(20, threshold // 20):
        return False
    if abs(dc) > max(1500.0, threshold * 3):
        return False
    return rms >= max(6.0, threshold / 10.0)


def ready_url(ws_url: str, explicit: str = "") -> str:
    """/ready for a /ws endpoint, unless one was given explicitly.

    ``ws://host:port/ws`` -> ``http://host:port/ready``.
    """
    if explicit:
        return explicit
    http = "http://" if ws_url.startswith("ws://") else "https://"
    return http + ws_url.split("://", 1)[1].rsplit("/", 1)[0] + "/ready"


def stop_request(path: str) -> str:
    """Read a Neon Stop/Cancel request, if the control file has one.

    Invalid or unreadable files are treated as "no request": a broken control
    channel must never turn a live utterance into a cancellation.
    """
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    mode = str(payload.get("mode", "")).strip().lower()
    return mode if mode in ("stop", "cancel") else ""


def peak(data: bytes) -> int:
    """Largest absolute int16 sample in a PCM frame -- the cheap voice check.

    ``array`` rather than numpy: this runs once per 64 ms frame in a loop that
    must never be the thing that drops audio.
    """
    if not data:
        return 0
    samples = array.array("h")
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    if not samples:
        return 0
    return max(abs(value) for value in samples)


def frame_levels(data: bytes) -> tuple[int, float, float]:
    """Return (peak, rms, dc) for one int16 PCM frame.

    The extra stats are cheap enough for a 64 ms frame and make a full-scale
    but unintelligible input distinguishable from a quiet room. No PyAudio call
    and no stream access is needed -- this works on the bytes already read.
    """
    if not data:
        return 0, 0.0, 0.0
    samples = array.array("h")
    samples.frombytes(data[: len(data) - (len(data) % 2)])
    if not samples:
        return 0, 0.0, 0.0
    count = len(samples)
    total = sum(samples)
    rms = math.sqrt(sum(value * value for value in samples) / count)
    return max(abs(value) for value in samples), rms, total / count


def format_level_line(
    peak: int, threshold: int, speech_frames: int, frames: int, device: int,
    rms: int = 0, dc: int = 0, clipped_frames: int = 0,
) -> str:
    """One parseable stderr line describing the mic signal for this capture.

    The original five keys keep their order; the signal-shape keys are appended
    so older parsers still see the prefix they already understood.
    """
    return (
        f"level: peak={peak} threshold={threshold} "
        f"speech_frames={speech_frames} frames={frames} device={device} "
        f"rms={rms} dc={dc} clipped_frames={clipped_frames}"
    )


class SilenceDetector:
    """Stop conditions for a push-to-talk turn: speak, then pause.

    Recording ends only once speech has actually been seen -- a quiet room must
    not end the turn before the operator says anything -- and then once the
    audio stays below the threshold for ``silence_ms``. ``max_seconds`` is the
    backstop for a room that never goes quiet.
    """

    def __init__(
        self,
        threshold: int,
        silence_ms: int,
        max_seconds: float,
        no_speech_seconds: float = 0.0,
    ) -> None:
        self.threshold = threshold
        self.silence_ms = silence_ms
        self.max_seconds = max_seconds
        self.no_speech_seconds = no_speech_seconds
        self.speech_seen = False
        self.silent_ms = 0.0
        self.peak_seen = 0
        self.started = time.monotonic()

    def feed(self, frame_peak: int, frame_ms: float) -> bool:
        """Feed one frame; True means stop recording."""
        # Recorded even below the threshold: when nothing is ever transcribed,
        # the loudest frame seen is the difference between "the operator said
        # nothing" and "the microphone is muted", and only one of those is a
        # problem worth sending an operator into Windows sound settings for.
        self.peak_seen = max(self.peak_seen, frame_peak)
        if frame_peak >= self.threshold:
            self.speech_seen = True
            self.silent_ms = 0.0
        elif self.speech_seen:
            self.silent_ms += frame_ms
        if self.speech_seen and self.silent_ms >= self.silence_ms:
            return True
        elapsed = time.monotonic() - self.started
        if (
            self.no_speech_seconds
            and not self.speech_seen
            and elapsed >= self.no_speech_seconds
        ):
            return True
        return elapsed >= self.max_seconds

    @property
    def elapsed(self) -> float:
        """Seconds since the first frame."""
        return time.monotonic() - self.started


class UtteranceCollector:
    """Collect the final result of one continuous-session segment.

    Partials are deliberately ignored because they are replacement text for a
    segment, not appended words. Only the server's final result commits an
    utterance to the hands-free pipeline.
    """

    def __init__(self) -> None:
        self.text = ""
        self.complete = False

    def add(self, message: dict) -> None:
        if message.get("is_partial"):
            return
        self.text = str((message.get("data") or {}).get("text", "")).strip()
        self.complete = True

    def reset(self) -> None:
        self.text = ""
        self.complete = False


def final_texts(messages: Iterable[dict]) -> str:
    """Assemble the transcript from final results only.

    Partials replace each other and carry committed prefixes, so appending them
    would produce "Reality Reality is created ...". Finals are disjoint: each
    one is the complete text of one segment.
    """
    finals: list[str] = []
    for message in messages:
        if message.get("is_partial"):
            continue
        text = str((message.get("data") or {}).get("text", "")).strip()
        if text:
            finals.append(text)
    return " ".join(finals)


def start_message(model: str, language: str = "", prompt: str = "") -> dict:
    """The ``start`` frame: every field optional, and absent means absent.

    The protocol has no empty-string language -- auto-detect is spelled by
    *omitting* the field, and the server rejects ``""`` outright as an unknown
    language. So an empty language and an empty vocabulary hint are both
    dropped rather than sent as empty values.
    """
    message: dict[str, Any] = {"type": "start", "model": model}
    if language:
        message["language"] = language
    if prompt:
        message["prompt"] = prompt
    return message


def check_ready(ready_url_: str, timeout: float = 3.0) -> dict:
    """GET /ready. Raises OSError with a readable reason when unreachable."""
    with urllib.request.urlopen(ready_url_, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    version = payload.get("protocol_version")
    if version != PROTOCOL_VERSION:
        raise OSError(
            f"the sidecar speaks protocol v{version}, this client speaks "
            f"v{PROTOCOL_VERSION} -- update whichever is older"
        )
    return payload


# --------------------------------------------------------------------------
# the parts that need a microphone
# --------------------------------------------------------------------------

def resolve_input_device(audio, device: int) -> tuple[int, str]:
    """Validate the configured input index, falling back to Windows' default.

    A device index is machine-local.  A config copied from another PC must not
    turn the microphone into a silent no-op just because index 8 no longer
    exists; fall back to the default input and say so out loud.
    """
    try:
        default = int(audio.get_default_input_device_info()["index"])
    except Exception:
        default = -1
    if device < 0:
        return default, ""
    try:
        count = int(audio.get_device_count())
        if 0 <= device < count:
            info = audio.get_device_info_by_index(device)
            channels = (
                int(info.get("maxInputChannels", 0))
                if isinstance(info, dict) else 0
            )
            if channels > 0:
                return device, ""
    except Exception:
        pass
    return (
        default,
        f"configured input device {device} is unavailable; "
        f"using default input device {default}",
    )


def _open_stream(device: int):
    """Open the mic: 16 kHz, mono, int16. Raises OSError when there is none."""
    try:
        import pyaudio  # noqa: PLC0415 -- deliberately late
    except ImportError as exc:  # pragma: no cover - environment problem
        raise OSError(f"PyAudio is not installed in this interpreter: {exc}") from exc

    audio = pyaudio.PyAudio()
    index, warning = resolve_input_device(audio, device)
    if warning:
        print(warning, file=sys.stderr)
    try:
        stream = audio.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=SAMPLE_RATE,
            input=True,
            input_device_index=index if index >= 0 else None,
            frames_per_buffer=CHUNK_SIZE,
        )
    except OSError:
        audio.terminate()
        raise
    return audio, stream, index


def stream_details(audio, stream, index: int) -> str:
    """Describe the already-open stream without opening or reading anything."""
    details = []
    try:
        info = audio.get_device_info_by_index(index)
        if isinstance(info, dict):
            name = str(info.get("name", "")).strip()
            if name:
                details.append('name="' + name.replace('"', "'") + '"')
    except Exception:
        pass
    try:
        details.append(f"channels={int(stream.get_channels())}")
    except Exception:
        details.append("channels=1")
    try:
        details.append(f"rate={int(stream.get_rate())}")
    except Exception:
        details.append(f"rate={SAMPLE_RATE}")
    return " ".join(details)


def _reader(ws, results: "queue.Queue", stop: threading.Event) -> None:
    """Drain the socket on a thread.

    ``recv`` blocks, so reading it on the recording thread would stop the
    microphone; partials would then arrive in bursts and the operator would
    watch their words lag. Close is initiated by the main thread, which makes
    this thread's blocked ``recv`` raise -- that is the loop's exit, not a bug.

    A read timeout is an idle tick, not a dropped connection: keep polling so
    websocket-client can auto-answer the server's keepalive pings from inside
    ``recv``. Every other exception still ends the thread as before.
    """
    # Late import keeps this script stdlib-only at module scope. websocket-client
    # exports WebSocketTimeoutException from its package root and raises it for
    # read timeouts; TimeoutError is the built-in it translates from.
    try:
        import websocket  # noqa: PLC0415 -- deliberately late, as in main()
        timeout_exc = getattr(websocket, "WebSocketTimeoutException", None)
    except ImportError:  # pragma: no cover - only test stubs lack the package
        timeout_exc = None
    if not (isinstance(timeout_exc, type) and issubclass(timeout_exc, BaseException)):
        timeout_exc = TimeoutError
    read_timeouts = (timeout_exc, TimeoutError)

    while not stop.is_set():
        try:
            message = ws.recv()
        except read_timeouts:
            # The unchanged 10 s socket timeout is our poll interval. With no
            # speech there are no frames to read, but stopping here would leave
            # nobody to pong and uvicorn would reset the socket at ~40 s.
            # stop (including the main loop's max-seconds deadline) is rechecked
            # at the top of the loop; nothing here delays it.
            continue
        except Exception:  # socket closed, or closing
            break
        if message is None:
            break
        if isinstance(message, str):
            try:
                results.put(json.loads(message))
            except ValueError:
                continue
    stop.set()


def _continuous_loop(
    args,
    ws,
    stream,
    results: "queue.Queue[dict]",
    websocket,
    stats: dict,
) -> int:
    """Run many utterances over one websocket; return the process exit code.

    ``flush`` makes the server finalise the current segment and blocks its
    receive loop until the final result is out. Microphone frames read during
    that window are buffered locally and sent once the final arrives, so no
    speech is dropped and no binary frame races the protocol control frame.
    """
    collector = UtteranceCollector()
    frame_ms = 1000.0 * CHUNK_SIZE / SAMPLE_RATE
    requested_mode = ""
    buffered: list[bytes] = []
    speech_seen = False
    silent_ms = 0.0
    flush_pending = False
    flush_deadline = 0.0
    stop_flush_deadline = 0.0
    connection_lost = ""

    ws.send(json.dumps(start_message(args.model, args.language, args.prompt)))

    def drain_results() -> None:
        while True:
            try:
                collector.add(results.get_nowait())
            except queue.Empty:
                return

    def emit_transcript() -> None:
        text = collector.text.strip()
        if text:
            print(json.dumps({
                "type": "transcript",
                "text": text,
                "peak": stats["peak"],
                "time": round(time.monotonic(), 3),
            }), flush=True)

    try:
        while True:
            requested_mode = control_mode(
                requested_mode, stop_request(args.control_file)
            )

            if flush_pending:
                drain_results()
                if collector.complete:
                    emit_transcript()
                    collector.reset()
                    flush_pending = False
                    stop_flush_deadline = 0.0
                    speech_seen = False
                    silent_ms = 0.0
                    for frame in buffered:
                        ws.send(frame, opcode=websocket.ABNF.OPCODE_BINARY)
                    buffered.clear()
                elif requested_mode == "cancel":
                    break
                elif requested_mode == "stop":
                    # Let a final that is already in flight land, but do not
                    # wait for the full model drain. The manager is holding
                    # the mic lock until this process exits.
                    if stop_flush_deadline == 0.0:
                        stop_flush_deadline = time.monotonic() + 0.2
                    elif time.monotonic() >= stop_flush_deadline:
                        break
                    time.sleep(0.02)
                    continue
                elif time.monotonic() >= flush_deadline:
                    # The server never committed the segment. Do not invent a
                    # transcript; carry on with the next utterance.
                    flush_pending = False
                    stop_flush_deadline = 0.0
                    collector.reset()
                    speech_seen = False
                    silent_ms = 0.0
                    for frame in buffered:
                        ws.send(frame, opcode=websocket.ABNF.OPCODE_BINARY)
                    buffered.clear()
                else:
                    time.sleep(0.02)
                    continue

            if requested_mode == "cancel":
                break
            if requested_mode == "stop" and not speech_seen:
                break

            data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            frame_peak, frame_rms, frame_dc = frame_levels(data)
            stats["frames"] += 1
            stats["peak"] = max(stats["peak"], frame_peak)
            stats["rms_sum"] += frame_rms
            stats["dc_sum"] += frame_dc
            speech = is_speech(frame_peak, frame_rms, frame_dc, args.threshold)
            if speech:
                stats["speech_frames"] += 1
            if frame_peak >= CLIPPED_FRAME_PEAK:
                stats["clipped"] += 1

            if flush_pending:
                buffered.append(data)
                continue

            if speech:
                speech_seen = True
                silent_ms = 0.0
            elif speech_seen:
                silent_ms += frame_ms

            requested_mode = control_mode(
                requested_mode, stop_request(args.control_file)
            )
            if requested_mode == "cancel":
                break
            ws.send(data, opcode=websocket.ABNF.OPCODE_BINARY)

            if speech_seen and (
                silent_ms >= args.silence_ms or requested_mode == "stop"
            ):
                ws.send(json.dumps({"type": "flush"}))
                flush_pending = True
                flush_deadline = time.monotonic() + final_drain_timeout(args.model)

        if requested_mode != "cancel":
            ws.send(json.dumps({"type": "stop"}))
    except (OSError, websocket.WebSocketException) as exc:
        connection_lost = f"{type(exc).__name__}: {exc}"
        print(f"\nsidecar connection dropped: {connection_lost}", file=sys.stderr)

    if requested_mode == "cancel":
        print("cancelled; nothing was sent", file=sys.stderr)
        return EXIT_CANCELLED
    if connection_lost:
        return EXIT_SIDECAR
    return EXIT_OK


def _continuous_session(args, audio, stream, device_index, websocket) -> int:
    """Own the full lifecycle of a long-lived hands-free recorder session."""
    api_key = api_key_from_env()
    header = [f"X-Api-Key: {api_key}"] if api_key else []
    details = stream_details(audio, stream, device_index)
    suffix = f" {details}" if details else ""
    print(f"listening on device {device_index} ...{suffix}", file=sys.stderr)

    stats = {
        "frames": 0,
        "peak": 0,
        "speech_frames": 0,
        "rms_sum": 0.0,
        "dc_sum": 0.0,
        "clipped": 0,
    }

    def emit_level() -> None:
        frames = stats["frames"]
        mean_rms = int(round(stats["rms_sum"] / frames)) if frames else 0
        mean_dc = int(round(stats["dc_sum"] / frames)) if frames else 0
        print(
            format_level_line(
                stats["peak"], args.threshold, stats["speech_frames"],
                frames, device_index, mean_rms, mean_dc, stats["clipped"],
            ),
            file=sys.stderr,
        )

    try:
        ws = websocket.create_connection(args.url, timeout=10, header=header)
    except Exception as exc:
        stream.close()
        audio.terminate()
        print(f"cannot open {args.url}: {exc}", file=sys.stderr)
        emit_level()
        return EXIT_SIDECAR

    results: "queue.Queue[dict]" = queue.Queue()
    stop = threading.Event()
    reader = threading.Thread(target=_reader, args=(ws, results, stop), daemon=True)
    reader.start()
    try:
        return _continuous_loop(args, ws, stream, results, websocket, stats)
    finally:
        stop.set()
        try:
            ws.close()
        except Exception:
            pass
        reader.join(timeout=1.0)
        stream.close()
        audio.terminate()
        emit_level()


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)

    # Mic signal counters are kept here rather than only inside the detector:
    # a Stop request short-circuits detector.feed(), but the frame that was
    # already read still belongs in the level report and the silence gate.
    level_peak = 0
    level_speech_frames = 0
    level_frames = 0
    level_device = args.device
    level_rms_sum = 0.0
    level_dc_sum = 0.0
    level_clipped_frames = 0

    def emit_level() -> None:
        if level_frames:
            mean_rms = int(round(level_rms_sum / level_frames))
            mean_dc = int(round(level_dc_sum / level_frames))
        else:
            mean_rms = 0
            mean_dc = 0
        print(
            format_level_line(
                level_peak, args.threshold, level_speech_frames,
                level_frames, level_device, mean_rms, mean_dc,
                level_clipped_frames,
            ),
            file=sys.stderr,
        )

    # Fail before opening the microphone if there is nothing to talk to: a
    # sidecar that is merely not started must not be reported as "no mic".
    try:
        payload = check_ready(ready_url(args.url, args.ready))
    except (OSError, ValueError) as exc:
        print(f"whisper sidecar unreachable: {exc}", file=sys.stderr)
        emit_level()
        return EXIT_SIDECAR

    models = payload.get("models") or []
    if args.model and models and args.model not in models:
        print(
            f"model {args.model!r} is not loaded; this sidecar has {models}",
            file=sys.stderr,
        )
        emit_level()
        return EXIT_SIDECAR

    try:
        import websocket  # noqa: PLC0415 -- deliberately late
    except ImportError as exc:  # pragma: no cover - environment problem
        print(f"websocket-client is not installed in this interpreter: {exc}", file=sys.stderr)
        emit_level()
        return EXIT_SIDECAR

    try:
        audio, stream, device_index = _open_stream(args.device)
    except OSError as exc:
        print(f"no microphone: {exc}", file=sys.stderr)
        emit_level()
        return EXIT_MIC

    if args.continuous:
        return _continuous_session(args, audio, stream, device_index, websocket)

    level_device = device_index

    frame_ms = 1000.0 * CHUNK_SIZE / SAMPLE_RATE
    detector = SilenceDetector(
        args.threshold, args.silence_ms, args.max_seconds,
        args.no_speech_seconds,
    )
    results: "queue.Queue[dict]" = queue.Queue()
    stop = threading.Event()
    requested_mode = ""

    api_key = api_key_from_env()
    header = [f"X-Api-Key: {api_key}"] if api_key else []
    details = stream_details(audio, stream, device_index)
    suffix = f" {details}" if details else ""
    print(f"listening on device {device_index} ...{suffix}", file=sys.stderr)
    try:
        ws = websocket.create_connection(args.url, timeout=10, header=header)
    except Exception as exc:
        stream.close()
        audio.terminate()
        print(f"cannot open {args.url}: {exc}", file=sys.stderr)
        emit_level()
        return EXIT_SIDECAR

    reader = threading.Thread(target=_reader, args=(ws, results, stop), daemon=True)
    reader.start()

    finals: list[dict] = []
    last_partial = ""
    connection_lost: Optional[str] = None
    try:
        ws.send(json.dumps(start_message(args.model, args.language, args.prompt)))

        # One read per loop: feeding the detector a frame and then reading a
        # *different* frame to send would halve what the detector sees, making
        # the silence timeout take twice as long as it says.
        while True:
            # Poll on every frame: reading only while no mode was set meant a
            # Stop could never be upgraded to a Cancel.
            requested_mode = control_mode(
                requested_mode, stop_request(args.control_file)
            )
            if requested_mode == "cancel":
                break
            data = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            frame_peak, frame_rms, frame_dc = frame_levels(data)
            level_frames += 1
            level_peak = max(level_peak, frame_peak)
            level_rms_sum += frame_rms
            level_dc_sum += frame_dc
            speech = is_speech(frame_peak, frame_rms, frame_dc, args.threshold)
            if speech:
                level_speech_frames += 1
            if frame_peak >= CLIPPED_FRAME_PEAK:
                level_clipped_frames += 1
            if requested_mode == "stop" or detector.feed(
                args.threshold if speech else 0, frame_ms
            ):
                break
            # A Cancel may have arrived while this frame was being read. Never
            # put an already-read frame on the wire after that request.
            requested_mode = control_mode(
                requested_mode, stop_request(args.control_file)
            )
            if requested_mode in ("stop", "cancel"):
                break
            ws.send(data, opcode=websocket.ABNF.OPCODE_BINARY)
            # Partials are the only feedback the operator gets while speaking;
            # reprint the line in place rather than growing a log.
            drained = False
            while True:
                try:
                    message = results.get_nowait()
                except queue.Empty:
                    break
                drained = True
                if message.get("is_partial"):
                    text = str((message.get("data") or {}).get("text", "")).strip()
                    if text != last_partial:
                        last_partial = text
                        print(f"\r  {text:<60}", end="", file=sys.stderr, flush=True)
                else:
                    finals.append(message)
            if drained:
                print(file=sys.stderr)

        # Flush what is queued, then close the session the way the protocol
        # asks. `stop` is what makes the server finalise the last segment.
        # Cancel deliberately skips both frames: nothing may be transcribed or
        # handed back to the chat pipeline once a Cancel was requested.
        if requested_mode != "cancel":
            ws.send(json.dumps({"type": "flush"}))
            ws.send(json.dumps({"type": "stop"}))
            deadline = time.monotonic() + final_drain_timeout(args.model)
            while time.monotonic() < deadline:
                try:
                    message = results.get(timeout=0.2)
                except queue.Empty:
                    if stop.is_set():
                        break
                    continue
                if message.get("is_partial") is False:
                    finals.append(message)
    except KeyboardInterrupt:  # operator aborted mid-phrase
        print("\naborted.", file=sys.stderr)
    except (OSError, websocket.WebSocketException) as exc:
        # A socket that dies mid-utterance is the sidecar's problem, not the
        # microphone's, and it must not escape as an unhandled traceback out
        # of a chat mode -- that reads as Alan breaking rather than as a
        # connection dropping, and it takes the whole mode down with it.
        connection_lost = f"{type(exc).__name__}: {exc}"
        print(f"\nsidecar connection dropped: {connection_lost}", file=sys.stderr)
    finally:
        stop.set()
        try:
            ws.close()
        except Exception:
            pass
        reader.join(timeout=1.0)
        stream.close()
        audio.terminate()

    if requested_mode == "cancel":
        print("cancelled; nothing was sent", file=sys.stderr)
        emit_level()
        return EXIT_CANCELLED

    if connection_lost is not None:
        # Anything transcribed before the drop is not trustworthy -- the
        # stream stopped mid-utterance -- and reporting it as silence would
        # blame the microphone for a sidecar that went away.
        emit_level()
        return EXIT_SIDECAR

    transcript = final_texts(finals)
    # A stuck ASR loop can emit text from room noise alone. No frame above the
    # threshold means there was no speech to transcribe, so discard that text
    # instead of sending it to the chat pipeline.
    # The gate now uses a sustained signal (is_speech) rather than a single
    # peak sample, so real quiet speech survives while room noise does not.
    heard_nothing = level_speech_frames == 0
    if heard_nothing:
        transcript = ""
    if transcript:
        print(transcript)
    elif heard_nothing or not detector.speech_seen:
        # "No speech above the threshold" is true but useless: it is equally
        # consistent with a quiet room and with a muted microphone, and only
        # one of those is worth an operator's time. The loudest frame seen
        # separates them.
        print(
            f"heard nothing: the loudest frame reached {level_peak}, "
            f"and the threshold is {detector.threshold}",
            file=sys.stderr,
        )
        if level_peak < detector.threshold // 2:
            print(
                "  that is room noise, not speech -- the microphone in use is "
                "likely muted, too quiet, or not the one you are speaking "
                "into.\n  check Windows Sound settings > Recording and set "
                "[voice] device in config\\settings.toml to the index of the "
                "input that carries signal.",
                file=sys.stderr,
            )
    emit_level()
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - needs a microphone
    sys.exit(main())
