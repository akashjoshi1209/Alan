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
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .audio_engine import AudioEngine
from .config import HOME, VoiceSettings

#: The pinned sidecar source (git-ignored; restored by a clone + setup).
VENDOR = HOME / "vendor" / "whisper-flow"
#: The sidecar interpreter. Voice needs it; nothing else in Alan does.
RECORDER_PY = HOME / "env" / "whisper" / "python" / "python.exe"
#: The push-to-talk client. Standalone on purpose: see this module's docstring.
RECORDER = HOME / "src" / "whisper_recorder.py"
#: The wire protocol the client speaks (docs/protocol.md in the vendor clone).
PROTOCOL_VERSION = 1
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
            "run scripts\\setup-whisper.ps1"
        )
    if not RECORDER.is_file():
        return False, f"the recorder is missing ({RECORDER})"
    if not VENDOR.is_dir():
        return False, (
            f"the pinned source is missing ({VENDOR}) - clone it with "
            "git clone https://github.com/dimastatz/whisper-flow.git vendor\\whisper-flow"
        )
    return True, "installed"


def recorder_command(settings: VoiceSettings) -> list[str]:
    """argv for the push-to-talk client, built from settings.

    Assembled here rather than in PowerShell so the settings file is the single
    place a voice request is shaped, and so tests can assert the exact command
    without a microphone.
    """
    command = [
        str(RECORDER_PY),
        str(RECORDER),
        "--url", ws_url(settings),
        "--model", settings.model,
        "--silence-ms", str(settings.silence_ms),
        "--max-seconds", str(settings.max_seconds),
        "--threshold", str(settings.threshold),
        # Always sent, including the -1 default: an omitted flag and an
        # explicit -1 mean the same thing to the client, but spelling it out
        # keeps the command a complete record of the request that was made,
        # which is what the doctor and the tests both read.
        "--device", str(settings.device),
    ]
    # Only sent when set: the protocol spells auto-detect as the *absence* of
    # the language field, and "" is rejected as an unknown language. So an
    # empty setting must not become "--language ''".
    if settings.language:
        command += ["--language", settings.language]
    if settings.prompt:
        command += ["--prompt", settings.prompt]
    if settings.api_key:
        command += ["--api-key", settings.api_key]
    return command


def listen(
    settings: VoiceSettings,
    *,
    runner: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
    max_seconds: float | None = None,
) -> str:
    """Record one utterance and return the transcript ("" when nothing was said).

    Partials go to the terminal as the operator speaks -- the client writes
    them to stderr, which stays attached to the console -- while only the final
    transcript is captured from stdout. The process is bounded: the client
    stops itself on silence, and this wait is bounded again in case a wedged
    socket never gets there.
    """
    budget = max_seconds if max_seconds is not None else settings.max_seconds
    try:
        result = runner(
            recorder_command(settings),
            # stdout is the answer, so it is captured. stderr deliberately is
            # *not*: the client writes "listening on device N ..." and every
            # live partial there, and that is the only sign the mode is alive
            # while the operator is still talking. capture_output=True captures
            # both -- silencing all of it -- and a screen that shows nothing
            # after "voice mode on" is indistinguishable from a hang, which is
            # how a hands-free loop gets abandoned on its very first turn.
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            # Client start + model already loaded + the utterance itself, with
            # room for a slow first transcription.
            timeout=budget + 60.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"voice capture timed out after {budget + 60.0:.0f}s - the sidecar "
            "may still be loading its model; see data\\logs\\whisper"
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"could not run the voice client: {exc}") from exc
    if result.returncode != 0:
        # stderr was inherited, so the client's own explanation has already
        # been printed to the console by the time this raises. The tail is the
        # compact summary that keeps the exception useful when nothing was
        # captured -- and it degrades to the exit code rather than to None.
        detail = (result.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else f"exit code {result.returncode}"
        raise RuntimeError(f"voice capture failed: {tail}")
    return (result.stdout or "").strip()


def _whisper_transport(
    settings: VoiceSettings,
    engine: AudioEngine,
    *,
    runner: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
) -> str:
    """Capture microphone audio via AudioEngine and stream it to the whisper sidecar.

    This replaces the subprocess-based whisper_recorder.py for microphone
    capture when PyAudio is available in the main process. The whisper sidecar
    remains a separate inference service; only the PCM transport moves into
    the main process.

    Protocol frames sent over WebSocket:
      * start (JSON)     -- before any audio, with model name
      * audio (binary)   -- 16 kHz mono int16 PCM, 1024 samples per frame
      * flush (JSON)     -- signals end of audio
      * stop (JSON)      -- tells the server to finalise and close

    Returns the final transcript (may be empty).
    """
    import websocket  # noqa: PLC0415 -- websocket-client lives in the sidecar interpreter

    url = ws_url(settings)
    header = [f"X-Api-Key: {settings.api_key}"] if settings.api_key else []

    finals: list[str] = []
    last_partial = ""
    stop_evt = threading.Event()
    transcript_lock = threading.Lock()

    def on_message(ws, message):
        nonlocal last_partial
        if isinstance(message, str):
            try:
                payload = json.loads(message)
            except ValueError:
                return
            if payload.get("is_partial"):
                text = str((payload.get("data") or {}).get("text", "")).strip()
                if text and text != last_partial:
                    last_partial = text
                    print(f"\r  {text:<60}", end="", file=sys.stderr, flush=True)
            else:
                text = str((payload.get("data") or {}).get("text", "")).strip()
                if text:
                    with transcript_lock:
                        finals.append(text)
        elif stop_evt.is_set():
            ws.close()

    def on_error(ws, error):
        print(f"\nwhisper transport error: {error}", file=sys.stderr)

    def on_close(ws, close_status_code, close_msg):
        stop_evt.set()

    ws = websocket.WebSocketApp(
        url,
        header=header,
        on_message=on_message,
        on_error=on_error,
        on_close=on_close,
    )

    # Start the WebSocket in a background thread so we can send frames while
    # receiving transcription results.
    ws_thread = threading.Thread(target=ws.run_forever, daemon=True)
    ws_thread.start()

    # Wait for the socket to connect.
    deadline = time.monotonic() + 10.0
    while not ws.sock or not ws.sock.connected:
        if time.monotonic() > deadline:
            ws.close()
            ws_thread.join(timeout=2.0)
            raise RuntimeError("whisper WebSocket failed to connect")
        time.sleep(0.05)

    try:
        # Send the start frame.
        ws.send(
            json.dumps(
                {
                    "type": "start",
                    "model": settings.model,
                    **({"language": settings.language} if settings.language else {}),
                }
            )
        )

        # Capture and forward mic frames until silence or max seconds.
        frame_ms = 1000.0 * engine._frames_per_buffer / engine._sample_rate
        silent_ms = 0.0
        speech_seen = False
        started = time.monotonic()
        max_s = settings.max_seconds

        while not stop_evt.is_set() and (time.monotonic() - started) < max_s:
            frame = engine.get_mic_capture_frame(timeout=0.1)
            if frame is None:
                continue

            # Voice activity detection: simple peak threshold.
            peak = 0
            if frame.data:
                import array as _array

                samples = _array.array("h")
                samples.frombytes(
                    frame.data[: len(frame.data) - (len(frame.data) % 2)]
                )
                if samples:
                    peak = max(abs(v) for v in samples)

            if peak >= settings.threshold:
                speech_seen = True
                silent_ms = 0.0
            elif speech_seen:
                silent_ms += frame_ms

            if speech_seen and silent_ms >= settings.silence_ms:
                break

            try:
                ws.send(frame.data, opcode=websocket.ABNF.OPCODE_BINARY)
            except Exception:
                break

        # Flush and stop.
        try:
            ws.send(json.dumps({"type": "flush"}))
            ws.send(json.dumps({"type": "stop"}))
        except Exception:
            pass

        # Drain final results.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not stop_evt.is_set():
            with transcript_lock:
                pending = list(finals)
                finals.clear()
            if pending:
                # Already collected; just wait for the socket to close.
                pass
            time.sleep(0.1)
            if stop_evt.is_set():
                break

    finally:
        stop_evt.set()
        try:
            ws.close()
        except Exception:
            pass
        ws_thread.join(timeout=2.0)

    transcript = " ".join(t for t in finals if t)
    if transcript:
        print(transcript)
    elif not speech_seen:
        print(
            f"heard nothing: the loudest frame reached {0}, "
            f"and the threshold is {settings.threshold}",
            file=sys.stderr,
        )
    return transcript


def listen_via_engine(
    settings: VoiceSettings,
    engine: AudioEngine,
    *,
    runner: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run,
) -> str:
    """Record one utterance using AudioEngine-owned microphone capture.

    The microphone is opened and owned by *engine* in the main process.
    Captured PCM frames are streamed to the whisper WebSocket sidecar for
    transcription. Whisper remains a separate inference service.

    Returns the transcript (may be empty).  Never raises -- failures return
    an empty transcript with a diagnostic printed to stderr.
    """
    try:
        # Reserve the mic through the engine.
        if not engine.reserve_mic(threading.get_ident()):
            print("microphone is in use — try again", file=sys.stderr)
            return ""

        try:
            # Open the mic stream with a callback that feeds the capture
            # transport. The callback itself just returns silence; frame
            # delivery happens via get_mic_capture_frame().
            def _mic_callback(in_data, frame_count, time_info, status):
                return (b"\x00" * frame_count * 2, pyaudio.paContinue)

            import pyaudio  # noqa: PLC0415 -- PyAudio lives in the sidecar interpreter

            if not engine.open_mic_stream(_mic_callback):
                print("could not open microphone stream", file=sys.stderr)
                return ""

            try:
                # Start the background capture loop.
                engine.start_mic_capture(_mic_callback)
                transcript = _whisper_transport(settings, engine, runner=runner)
            finally:
                engine.stop_mic_capture()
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


def _play(wav: bytes, engine: Optional[AudioEngine] = None) -> None:
    """Write the WAV to a scratch file and play it through the default device.

    A file rather than ``SND_MEMORY``: winsound's in-memory path is fussy about
    buffer lifetime across Python versions, and a one-line scratch file works
    on all of them. Deleted after, so a session of replies leaves no litter.

    If ``engine`` is provided, the WAV payload is parsed and submitted to the
    engine's reference buffer for future AEC use. Only the raw PCM payload is
    submitted; WAV headers are not stored.
    """
    import winsound  # Windows-only, imported lazily: a non-Windows run that
                     # only checks readiness must not fail to import here.

    engine_proc = None
    if engine is not None:
        # Try to use AudioEngine-managed playback first.
        try:
            engine_proc = _play_via_engine(wav, engine)
            if engine_proc:
                return  # Playback delegated to AudioEngine callback thread.
        except Exception:
            # Fall through to winsound fallback below.
            pass

    # Fallback: winsound PlaySound (original behaviour).
    handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    path = Path(handle.name)
    try:
        handle.write(wav)
        handle.close()
        winsound.PlaySound(str(path), winsound.SND_FILENAME)
    finally:
        path.unlink(missing_ok=True)

    # Submit WAV to the reference buffer if an engine is provided.
    # Parse the WAV container to extract raw PCM payload and metadata.
    # Synthesis completion time is recorded here; this is NOT the time the
    # audio actually starts playing through the speaker (winsound.PlaySound
    # is synchronous and provides no timing callback).
    if engine is not None:
        try:
            with BytesIO(wav) as wav_buf:
                with wave.open(wav_buf, "rb") as w:
                    sample_rate = w.getframerate()
                    channels = w.getnchannels()
                    sample_width = w.getsampwidth()
                    n_frames = w.getnframes()
                    pcm_data = w.readframes(n_frames)
            frame_count = len(pcm_data) // (sample_width * channels)
            duration_seconds = (
                len(pcm_data) / (sample_width * channels) / sample_rate
                if sample_rate > 0 and sample_width > 0 and channels > 0
                else 0.0
            )
            engine.submit_frame(
                data=pcm_data,
                sample_rate=sample_rate,
                channels=channels,
                sample_width=sample_width,
                capture_time_monotonic=time.monotonic(),
            )
        except Exception:
            # Never let reference capture failure affect playback.
            pass


def _play_via_engine(wav: bytes, engine: AudioEngine) -> bool:
    """Play *wav* through the AudioEngine-managed output stream.

    Parses the WAV, submits PCM frames to the engine's reference buffer,
    and feeds them to the PyAudio output stream via a callback.

    Returns True if playback was delegated to the engine, False if the engine
    could not accept playback (e.g. not started or stream unavailable).
    """
    try:
        with BytesIO(wav) as wav_buf:
            with wave.open(wav_buf, "rb") as w:
                sample_rate = w.getframerate()
                channels = w.getnchannels()
                sample_width = w.getsampwidth()
                pcm_data = w.readframes(w.getnframes())

        # Split into engine-sized frames.
        frame_bytes = engine._frames_per_buffer * sample_width * channels
        chunks = [
            pcm_data[i : i + frame_bytes]
            for i in range(0, len(pcm_data), frame_bytes)
        ]
        if not chunks:
            return False

        # Capture submission time for reference buffer alignment.
        submit_time = time.monotonic()

        # Reserve the TTS device.
        if not engine.reserve_tts(threading.get_ident()):
            return False

        try:
            # Open the output stream if not already open.
            if not engine._output_stream_active:
                callback = _make_tts_output_callback(engine)
                if not engine.open_output_stream(callback):
                    return False

            # Mark playback start time for the reference timeline.
            engine.register_playback_start(submit_time)

            # Submit each chunk to the engine's output queue.
            for chunk in chunks:
                engine.submit_output_frame(
                    chunk,
                    sample_rate=sample_rate,
                    channels=channels,
                    sample_width=sample_width,
                    submit_time_monotonic=submit_time,
                )

        except Exception:
            # On any failure, release the TTS reservation.
            engine.release_tts(threading.get_ident())
            raise

        return True

    except Exception:
        # Never let TTS submission failure crash the caller.
        return False


def _make_tts_output_callback(engine: AudioEngine):
    """Create a PyAudio output callback bound to *engine*."""

    def callback(
        in_data: bytes, frame_count: int, time_info: dict, status: int
    ) -> tuple[bytes, int]:
        import pyaudio  # noqa: PLC0415 -- PyAudio lives in the sidecar interpreter

        frame_bytes = frame_count * 2  # int16 mono
        with engine._output_buffer_lock:
            if engine._output_buffer:
                chunk = engine._output_buffer.popleft()
                engine._output_buffer_bytes -= len(chunk)
                # Track playback position for the reference timeline.
                engine.register_playback_frames(frame_count)
            else:
                chunk = b"\x00" * frame_bytes  # Silence if buffer empty.

        return (chunk, pyaudio.paContinue)

    return callback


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
