"""Print the available audio devices as JSON, without opening a stream.

Run this only with the whisper interpreter (``env\\whisper\\python``), which is
the one that owns PyAudio. It initialises PyAudio, asks for device metadata,
prints JSON on stdout, and terminates. It never calls ``open()``, never reads
audio, and is never launched by Alan except from the explicit Neon
``List microphones`` button.
"""
from __future__ import annotations

import json
import sys

try:
    # Same interpreter, same directory: reuse the recorder's format constant.
    from whisper_recorder import SAMPLE_RATE
except Exception:  # pragma: no cover - only if copied outside src\
    SAMPLE_RATE = 16000  # duplicated from src/whisper_recorder.py


def _supports_16k_mono(audio, pyaudio, index: int):
    """Metadata-only check. True/False are answers; None means the call raised.

    This deliberately never calls ``open()``. Any exception from the metadata
    query is reported as null, never guessed as a negative answer.
    """
    try:
        return bool(audio.is_format_supported(
            rate=SAMPLE_RATE,
            input_device=int(index),
            input_channels=1,
            input_format=pyaudio.paInt16,
        ))
    except Exception:
        return None


def main() -> int:
    try:
        import pyaudio  # noqa: PLC0415 -- only the whisper interpreter has it
    except Exception as exc:
        print(f"PyAudio is unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    audio = None
    try:
        audio = pyaudio.PyAudio()
        try:
            default_info = audio.get_default_input_device_info()
            default_index = int(default_info.get("index", -1))
        except Exception:
            default_index = -1

        devices = []
        for index in range(int(audio.get_device_count())):
            info = audio.get_device_info_by_index(index)
            channels = int(info.get("maxInputChannels", 0) or 0)
            device = {
                "index": index,
                "name": str(info.get("name", "")).strip(),
                "maxInputChannels": channels,
                "defaultSampleRate": float(info.get("defaultSampleRate", 0.0)),
                "default_input": index == default_index,
            }
            if channels > 0:
                device["supports_16k_mono"] = _supports_16k_mono(
                    audio, pyaudio, index
                )
            devices.append(device)

        print(json.dumps({
            "ok": True,
            "default_input": default_index,
            "devices": devices,
        }))
        return 0
    except Exception as exc:
        print(
            f"could not enumerate audio devices: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    finally:
        if audio is not None:
            try:
                audio.terminate()
            except Exception:
                pass


if __name__ == "__main__":  # pragma: no cover - needs the whisper interpreter
    sys.exit(main())
