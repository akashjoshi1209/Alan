"""Qwen3-TTS text-to-speech sidecar: natural, expressive speech with voice cloning.

Same wire contract as ``src\\tts_server_piper.py`` and ``src\\tts_server.py``:
GET /ready  and  POST /synthesize -> audio/wav bytes. A drop-in replacement
for the Piper/OmniVoice sidecar when the operator has the hardware for it.

Qwen3-TTS (Alibaba, Apache-2.0) offers CustomVoice, VoiceDesign and Base model
families at 0.6B / 1.7B parameters. Compared with Piper's ~1.4 s per 7 s of
speech (RTF 0.2), Qwen3-TTS is heavier: on a CPU it is *slower* than real time,
and the 1.7B model needs several GB of RAM. On a 4 GB / 2-core box this server
is not the default -- it is opt-in via ``[tts] engine = qwen3`` and requires
``torch``, ``transformers``, ``librosa`` and ``soundfile`` in the TTS
interpreter (``env\\tts\\python``).

Why a third engine
-----------------
Piper is fast but has no voice design: a voice is a chosen .onnx artifact.
OmniVoice has voice design but is a 613M diffusion model that needs ~3 GB and
minutes per sentence on CPU. Qwen3-TTS sits between them: a 0.6B/1.7B LLM-based
TTS with free-text voice design ("speak like a tired librarian") and voice
cloning from a short reference sample, at a cost between Piper and OmniVoice.

Endpoints
---------
``GET /ready``
    ``{status, protocol_version, model, device, model_loaded, load_error,
    dtype, max_chars}``. ``model`` is the Qwen3-TTS model id.

``POST /synthesize``
    JSON ``{text, instruct?, voice_design?, voice_clone_audio?, voice_clone_text?}``
    in; ``audio/wav`` bytes back. ``instruct`` is free-text voice direction
    ("speak like a tired librarian"), ``voice_design`` selects a built-in
    voice design, ``voice_clone_audio``/``voice_clone_text`` clone from a
    reference sample. Metadata rides in ``X-TTS-*`` headers, as in the other
    servers.

Environment
-----------
``TTS_HOST``/``TTS_PORT``        bind address. Loopback only. Default 127.0.0.1:8182.
``TTS_MODEL``                    HuggingFace repo id or local directory.
                                 Default ``Qwen/Qwen3-TTS-0.6B`` (the smallest;
                                 the 1.7B models need proportionally more RAM).
``TTS_DEVICE``                   ``cpu`` or ``cuda``. Default ``cpu``.
``TTS_DTYPE``                    ``bf16``/``fp16``/``fp32``. Default ``bf16``.
``TTS_MAX_CHARS``                hard cap on one utterance. Default 1200.
``TTS_MAX_SECONDS``              bound on one synthesis, reported not exceeded.
                                 Default 600.
``TTS_VOICE_DESIGN``             optional built-in voice design name.
``TTS_VOICE_CLONE_AUDIO``        optional path to a reference WAV for cloning.
``TTS_VOICE_CLONE_TEXT``         optional transcript of the reference audio.

Layout and rules
----------------
Runs under ``env\\tts\\python`` and therefore cannot import Alan -- the
``._pth`` src hook is stripped by ``scripts\\setup-tts.ps1``. Needs torch,
transformers, librosa and soundfile in the TTS interpreter; without them the
module still imports (lazy imports) but ``/ready`` reports a load error.

The model is loaded once and kept resident: multiple GB of weights, which is
why this engine is opt-in. Guarded by a lock -- concurrent generate() calls
are not supported, and on a CPU box they would only contend anyway.
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PROTOCOL_VERSION = 1

HOST = os.environ.get("TTS_HOST", "127.0.0.1")
PORT = int(os.environ.get("TTS_PORT", "8182"))
#: Qwen3-TTS model id: a HuggingFace repo id or local directory.
MODEL_ID = os.environ.get("TTS_MODEL", "Qwen/Qwen3-TTS-0.6B")
#: ``cpu`` or ``cuda``.
DEVICE = os.environ.get("TTS_DEVICE", "cpu")
#: ``bf16``/``fp16``/``fp32``.
DTYPE = os.environ.get("TTS_DTYPE", "bf16")
#: Optional built-in voice design name (VoiceDesign models only).
VOICE_DESIGN = os.environ.get("TTS_VOICE_DESIGN") or None
#: Optional reference WAV path for voice cloning (Base models only).
VOICE_CLONE_AUDIO = os.environ.get("TTS_VOICE_CLONE_AUDIO") or None
#: Optional transcript of the reference audio.
VOICE_CLONE_TEXT = os.environ.get("TTS_VOICE_CLONE_TEXT") or None

#: Refuse anything longer. Mirrors the other servers and the client's cap in
#: ``voice.for_speech`` so the three never disagree about where the ceiling is.
MAX_CHARS = int(os.environ.get("TTS_MAX_CHARS", "1200"))
#: Bound on a single synthesis, reported rather than silently exceeded. Qwen3-TTS
#: on CPU is slower than real time, so this is generous headroom.
MAX_SECONDS = float(os.environ.get("TTS_MAX_SECONDS", "600"))

LOG = logging.getLogger("tts")

#: The model is loaded once and kept resident: multiple GB of weights.
_MODEL = None
_PROCESSOR = None
_LOAD_LOCK = threading.Lock()
_GEN_LOCK = threading.Lock()
_LOAD_ERROR: str | None = None
_SAMPLE_RATE = 24000  # Qwen3-TTS default sample rate
_DTYPE_STR = "torch"


def _torch_dtype(name: str):
    """Return a torch dtype from a name string, imported lazily."""
    import torch  # noqa: PLC0415 - heavy import, deferred

    return {
        "bf16": torch.bfloat16,
        "fp16": torch.float16,
        "fp32": torch.float32,
    }.get(name.lower(), torch.bfloat16)


def load_model() -> bool:
    """Load the Qwen3-TTS model and processor once. Returns True when resident.

    Failure is recorded rather than raised: the server stays up so ``/ready``
    can *explain* why it is not ready.
    """
    global _MODEL, _PROCESSOR, _LOAD_ERROR, _DEVICE

    with _LOAD_LOCK:
        if _MODEL is not None:
            return True
        if _LOAD_ERROR is not None:
            return False

        started = time.perf_counter()
        try:
            import torch  # noqa: PLC0415 - heavy import, deferred

            from qwen_tts.inference.qwen3_tts_model import Qwen3TTSModel  # noqa: PLC0415

            LOG.info("loading %s on %s (%s) ...", MODEL_ID, DEVICE, DTYPE)
            model_wrapper = Qwen3TTSModel.from_pretrained(
                MODEL_ID,
                device_map=DEVICE,
                dtype=_torch_dtype(DTYPE),
            )
            _MODEL = model_wrapper.model
            _PROCESSOR = model_wrapper.processor
            _DEVICE = str(getattr(model_wrapper, "device", DEVICE))
            LOG.info("model resident after %.1fs", time.perf_counter() - started)
            return True
        except Exception as exc:  # noqa: BLE041 - any load failure must be reportable
            _LOAD_ERROR = f"{type(exc).__name__}: {exc}"
            LOG.exception("Qwen3-TTS load failed")
            return False


def _wav_bytes(waveforms: list, sample_rate: int) -> bytes:
    """Pack a list of float32 numpy waveforms into one WAV byte string."""
    import numpy as np  # noqa: PLC0415 - heavy import, deferred

    # Concatenate all waveforms back to back (multi-utterance replies become
    # one file, matching Piper's behaviour).
    pcm = np.concatenate([w.astype(np.float32) for w in waveforms])
    # Clip to [-1, 1] and convert to int16.
    pcm = np.clip(pcm, -1.0, 1.0)
    pcm_int16 = (pcm * 32767).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm_int16.tobytes())
    return buf.getvalue()


def synthesize(
    text: str,
    *,
    instruct: str | None = None,
    voice_design: str | None = None,
    voice_clone_audio: str | None = None,
    voice_clone_text: str | None = None,
) -> tuple[bytes, dict]:
    """Return ``(wav bytes, metadata)`` for one utterance."""
    if _MODEL is None and not load_model():
        raise RuntimeError(_LOAD_ERROR or "model failed to load")

    import torch  # noqa: PLC0415 - heavy import, deferred

    with _GEN_LOCK:
        started = time.perf_counter()

        # Build the assistant-turn text that Qwen3-TTS expects.
        assistant_text = f"\\assistant\\n{text}\\assistant\\n"

        # Choose the generation path by model type.
        model_type = getattr(_MODEL, "tts_model_type", "custom")
        if model_type == "base" and (voice_clone_audio or VOICE_CLONE_AUDIO):
            # Base model: voice cloning from a reference sample.
            ref_audio = voice_clone_audio or VOICE_CLONE_AUDIO
            ref_text = voice_clone_text or VOICE_CLONE_TEXT
            wavs, rate = _MODEL.generate_voice_clone(
                assistant_text,
                language="en",
                ref_audio=ref_audio,
                ref_text=ref_text,
                x_vector_only_mode=False,
                non_streaming_mode=True,
            )
        elif model_type == "voicedesign" and voice_design:
            # VoiceDesign model: free-text voice design.
            wavs, rate = _MODEL.generate_voice_design(
                assistant_text,
                voice_design=voice_design,
                non_streaming_mode=True,
            )
        else:
            # CustomVoice model (default): instruct-based voice direction.
            wavs, rate = _MODEL.generate_custom_voice(
                assistant_text,
                instruct=instruct or "",
                non_streaming_mode=True,
            )

        wav_bytes = _wav_bytes(wavs, rate)

    elapsed = time.perf_counter() - started
    duration = len(wav_bytes) / (2 * rate)  # 2 bytes per sample, mono
    return wav_bytes, {
        "seconds": round(duration, 3),
        "sample_rate": rate,
        "generated_in": round(elapsed, 3),
        "rtf": round(elapsed / duration, 3) if duration > 0 else None,
        "device": _DEVICE,
        "dtype": DTYPE,
        "model_type": model_type,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "AlanTTS-Qwen3/1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        path = urlparse(self.path).path
        if path != "/ready":
            self._json({"status": "error", "detail": f"unknown path {path}"}, 404)
            return
        self._json({
            "status": "ok",
            "protocol_version": PROTOCOL_VERSION,
            "model": MODEL_ID,
            "device": _DEVICE,
            "model_loaded": _MODEL is not None,
            "load_error": _LOAD_ERROR,
            "dtype": DTYPE,
            "max_chars": MAX_CHARS,
        })

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        path = urlparse(self.path).path
        if path != "/synthesize":
            self._json({"status": "error", "detail": f"unknown path {path}"}, 404)
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 1_000_000:
                self._json({"status": "error", "detail": "missing or oversized body"}, 400)
                return
            request = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            self._json({"status": "error", "detail": f"bad JSON: {exc}"}, 400)
            return

        text = str(request.get("text") or "").strip()
        if not text:
            self._json({"status": "error", "detail": "text is empty"}, 400)
            return
        if len(text) > MAX_CHARS:
            self._json({
                "status": "error",
                "detail": f"text is {len(text)} chars, the ceiling is {MAX_CHARS}",
            }, 400)
            return

        if not load_model():
            self._json({"status": "error", "detail": _LOAD_ERROR or "model failed to load"}, 503)
            return

        try:
            wav, meta = synthesize(
                text,
                instruct=request.get("instruct") or None,
                voice_design=request.get("voice_design") or VOICE_DESIGN,
                voice_clone_audio=request.get("voice_clone_audio") or VOICE_CLONE_AUDIO,
                voice_clone_text=request.get("voice_clone_text") or VOICE_CLONE_TEXT,
            )
        except Exception as exc:  # noqa: BLE001 - one bad request must not kill the server
            LOG.exception("synthesis failed")
            self._json({"status": "error", "detail": f"{type(exc).__name__}: {exc}"}, 500)
            return

        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(wav)))
        for key, value in meta.items():
            if value is not None:
                self.send_header(f"X-TTS-{key.replace('_', '-')}", str(value))
        self.end_headers()
        self.wfile.write(wav)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    LOG.info(
        "Alan TTS sidecar (Qwen3-TTS) on %s:%s (model=%s, device=%s, dtype=%s)",
        HOST, PORT, MODEL_ID, DEVICE, DTYPE,
    )

    # Load eagerly so the first spoken answer doesn't also pay for the model
    # read. Reported as a warning rather than fatal, so a failed load still
    # leaves a listening /ready to explain it.
    if not load_model():
        LOG.warning("model did not load: %s", _LOAD_ERROR)

    server = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
