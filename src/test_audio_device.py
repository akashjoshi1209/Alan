"""Short, one-device microphone level check for Neon Voice diagnostics.

Run this ONLY with the whisper interpreter
(``env\\whisper\\python\\python.exe``), which owns PyAudio. It opens one input
stream for a few seconds, reads PCM, prints ONE JSON line, and exits. It never
writes audio, never transcribes, and never starts a sidecar. The desktop server
imports none of this; it launches it as a subprocess after its mic guards pass.
"""
from __future__ import annotations

import argparse
import array
import json
import math
import sys
import time

try:
    # Keep one source of truth with the recorder when this script sits in src\.
    from whisper_recorder import CHUNK_SIZE, CLIPPED_FRAME_PEAK, SAMPLE_RATE
except Exception:  # pragma: no cover - only if copied outside src\
    # Duplicated from src/whisper_recorder.py; do not change independently.
    SAMPLE_RATE = 16000
    CHUNK_SIZE = 1024
    CLIPPED_FRAME_PEAK = 32700

REQUESTED_FORMAT = "int16"
# Sample-level clipping uses the same numeric threshold as the recorder's
# frame-level peak, but counts every sample instead of one per buffer.
CLIPPED_SAMPLE_PEAK = CLIPPED_FRAME_PEAK


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read one microphone for a few seconds and print JSON."
    )
    parser.add_argument("--index", type=int, required=True,
                        help="PyAudio input device index")
    parser.add_argument("--seconds", type=float, default=3.0,
                        help="how long to read (default: 3)")
    return parser.parse_args(list(argv) if argv is not None else None)


def _error_payload(index: int | None, device: str, error: str,
                   seconds: float = 3.0) -> dict:
    """One complete JSON shape even for argument/import failures."""
    return {
        "ok": False,
        "index": index,
        "device": device,
        "requested": {
            "format": REQUESTED_FORMAT,
            "rate": SAMPLE_RATE,
            "channels": 1,
        },
        "opened": {"format": REQUESTED_FORMAT, "rate": 0, "channels": 0},
        "mode": "",
        "fallback_reason": "",
        "seconds": float(seconds),
        "frames": 0,
        "total_samples": 0,
        "peak": 0,
        "rms": 0,
        "dc_offset": 0,
        "clipped_frames": 0,
        "clipped_samples": 0,
        "elapsed_seconds": 0.0,
        "expected_frames": 0.0,
        "peaks_per_second": [],
        "error": " ".join(str(error or "").split())[:500],
        "native": None,
    }


class _Meter:
    """Accumulates int16 level facts without storing any audio."""

    def __init__(self, seconds: float) -> None:
        # One "frame" is one PCM buffer, matching whisper_recorder.py's
        # level_frames (16 kHz / 1024 samples per buffer ~= 15.6 per second).
        self.frames = 0
        self.total_samples = 0
        self._total = 0
        self._squares = 0.0
        self.peak = 0
        self.clipped_frames = 0
        self.clipped_samples = 0
        self.peaks_per_second = [0] * max(1, int(math.ceil(seconds)))
        self._start: float | None = None

    def add(self, data: bytes, now: float) -> None:
        if self._start is None:
            self._start = now
        if len(data) % 2:
            data = data[:-1]
        if not data:
            return
        samples = array.array("h")
        samples.frombytes(data)
        if sys.byteorder != "little":
            samples.byteswap()
        if not samples:
            return

        frame_peak = max(abs(value) for value in samples)
        self.frames += 1
        self.total_samples += len(samples)
        self._total += sum(samples)
        self._squares += sum(value * value for value in samples)
        self.peak = max(self.peak, frame_peak)
        # Keep the recorder-compatible buffer-level count for older readers.
        if frame_peak >= CLIPPED_FRAME_PEAK:
            self.clipped_frames += 1
        # Also count individual samples at the same numeric threshold. This is
        # the ratio the verdict uses; clipped_frames alone hides partial clips.
        self.clipped_samples += sum(
            1 for value in samples if abs(value) >= CLIPPED_SAMPLE_PEAK
        )

        second = max(0, int(now - self._start))
        if second >= len(self.peaks_per_second):
            self.peaks_per_second.extend(
                [0] * (second + 1 - len(self.peaks_per_second))
            )
        self.peaks_per_second[second] = max(
            self.peaks_per_second[second], frame_peak
        )

    def finish(self) -> tuple[int, int, int]:
        if not self.total_samples:
            return 0, 0, 0
        rms = int(round(math.sqrt(self._squares / self.total_samples)))
        dc = int(round(self._total / self.total_samples))
        return self.peak, rms, dc


def _read_measurement(pyaudio_module, audio, info, index: int, device: str,
                      rate: int, channels: int, seconds: float, mode: str,
                      fallback_reason: str = "") -> dict:
    """Open one stream, read for ``seconds``, always stop/close it."""
    pcm_format = getattr(pyaudio_module, "paInt16", 8)
    result = _error_payload(index, device, "", seconds)
    result["opened"] = {
        "format": REQUESTED_FORMAT, "rate": int(rate), "channels": int(channels),
    }
    result["mode"] = mode
    result["fallback_reason"] = fallback_reason
    # The recorder reads CHUNK_SIZE samples per buffer, so this is the number
    # of buffers a healthy live stream should deliver in ``seconds``.
    expected = round(seconds * rate / CHUNK_SIZE, 2) if CHUNK_SIZE else 0.0
    result["expected_frames"] = expected

    stream = None
    meter = _Meter(seconds)
    try:
        stream = audio.open(
            format=pcm_format,
            channels=int(channels),
            rate=int(rate),
            input=True,
            input_device_index=int(index),
            frames_per_buffer=CHUNK_SIZE,
        )
        started = time.monotonic()
        deadline = started + seconds
        while time.monotonic() < deadline:
            chunk = stream.read(CHUNK_SIZE, exception_on_overflow=False)
            meter.add(bytes(chunk), time.monotonic())
        elapsed_seconds = time.monotonic() - started
        peak, rms, dc = meter.finish()
        result.update({
            "ok": True,
            "frames": meter.frames,
            "total_samples": meter.total_samples,
            "peak": peak,
            "rms": rms,
            "dc_offset": dc,
            "clipped_frames": meter.clipped_frames,
            "clipped_samples": meter.clipped_samples,
            "elapsed_seconds": round(elapsed_seconds, 3),
            "expected_frames": expected,
            "peaks_per_second": meter.peaks_per_second,
            "error": "",
        })
    except Exception as exc:  # one JSON error line, never a traceback
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if stream is not None:
            try:
                stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
    return result


def main(argv=None) -> int:
    index = None
    device = ""
    seconds = 3.0
    try:
        args = parse_args(argv)
        index = args.index
        seconds = args.seconds
        if seconds <= 0:
            raise ValueError("--seconds must be greater than zero")
    except (SystemExit, ValueError, TypeError) as exc:
        print(json.dumps(_error_payload(None, "", f"invalid arguments: {exc}", 3.0)))
        return 2

    try:
        import pyaudio  # noqa: PLC0415 -- only the whisper interpreter has it
    except Exception as exc:
        print(json.dumps(_error_payload(index, "", f"PyAudio unavailable: {exc}", seconds)))
        return 1

    audio = None
    try:
        audio = pyaudio.PyAudio()
        info = audio.get_device_info_by_index(index)
        device = str(info.get("name", "")).strip()
        max_channels = int(info.get("maxInputChannels", 0) or 0)
        if max_channels <= 0:
            print(json.dumps(_error_payload(index, device, "not an input device", seconds)))
            return 1

        requested = {
            "format": REQUESTED_FORMAT,
            "rate": SAMPLE_RATE,
            "channels": 1,
        }
        primary = _read_measurement(
            pyaudio, audio, info, index, device,
            SAMPLE_RATE, 1, seconds, mode="requested16k",
        )
        if primary["ok"]:
            primary["requested"] = requested
            primary["native"] = None
            print(json.dumps(primary))
            return 0

        # Some Windows drivers expose only their native rate/channel count.
        # Retry once using metadata already returned by get_device_info_*.
        native_rate = int(float(info.get("defaultSampleRate", SAMPLE_RATE) or SAMPLE_RATE))
        native_channels = max(1, max_channels)
        native = _read_measurement(
            pyaudio, audio, info, index, device,
            native_rate, native_channels, seconds, mode="native",
            fallback_reason=primary["error"],
        )
        native["requested"] = requested
        # Report the native attempt both as the selected result and as a
        # separate, non-recursive block so the UI can print it verbatim.
        native_report = dict(native)
        native_report["native"] = None
        native["native"] = native_report
        print(json.dumps(native))
        return 0 if native["ok"] else 1
    except Exception as exc:
        print(json.dumps(_error_payload(index, device, f"{type(exc).__name__}: {exc}", seconds)))
        return 1
    finally:
        if audio is not None:
            try:
                audio.terminate()
            except Exception:
                pass


if __name__ == "__main__":  # pragma: no cover - needs the whisper interpreter
    sys.exit(main())
