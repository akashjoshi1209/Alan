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
            devices.append({
                "index": index,
                "name": str(info.get("name", "")).strip(),
                "maxInputChannels": int(info.get("maxInputChannels", 0)),
                "defaultSampleRate": float(info.get("defaultSampleRate", 0.0)),
                "default_input": index == default_index,
            })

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
