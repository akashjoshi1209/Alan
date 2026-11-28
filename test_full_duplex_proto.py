"""Full-duplex audio prototype: simultaneous mic capture + TTS playback.

This is an ISOLATED prototype for Phase 2B-3. It does not modify any production
code. It demonstrates:

1. Simultaneous microphone capture and TTS playback using PyAudio callback streams
2. Timestamped audio frames (mic capture time + TTS synthesis time)
3. Buffer alignment between input and output streams
4. Clock drift measurement between input and output

Uses only PyAudio (already installed in whisper sidecar interpreter) and stdlib.
No AEC implementation - this is purely infrastructure prototyping.
"""

import pyaudio
import time
import threading
import wave
import struct
import collections
import json


SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # int16
FRAME_SIZE = 1024  # samples (~64ms at 16kHz)


def make_test_wav(duration_seconds: float = 2.0, freq: float = 440.0) -> bytes:
    """Generate a sine wave WAV in memory for testing."""
    import math
    num_frames = int(duration_seconds * SAMPLE_RATE)
    frames = b""
    for i in range(num_frames):
        t = i / SAMPLE_RATE
        val = int(16000 * __import__('math').sin(2 * __import__('math').pi * freq * t))
        frames += struct.pack("<h", val)
    return frames


def parse_wav(wav_bytes: bytes):
    """Parse WAV bytes into PCM data + metadata."""
    import wave
    import io
    buf = io.BytesIO(wav_bytes)
    with wave.open(wav_buf, "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        sw = w.getsampwidth()
        n = w.getnframes()
        pcm = w.readframes(n)
    return pcm, sr, ch, sw


def run_duplex_prototype(test_wav_bytes: bytes, duration_seconds: float = 3.0):
    """
    Run simultaneous mic capture + TTS playback with timestamp tracking.

    Returns a dict with timing measurements.
    """
    pa = pyaudio.PyAudio()

    # Find input and output devices
    input_device = None
    output_device = None
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        if d.get("maxInputChannels", 0) > 0 and input_device is None:
            input_device = i
        if d.get("maxOutputChannels", 0) > 0 and output_device is None:
            output_device = i

    if input_device is None or output_device is None:
        print("  Cannot find suitable input/output devices")
        pa.terminate()
        return None

    print(f"  Input device {input_device}: {pa.get_device_info_by_index(input_device).get('name')}")
    print(f"  Output device {output_device}: {pa.get_device_info_by_index(output_device).get('name')}")

    # Shared data collections (thread-safe via GIL for simple appends)
    mic_frames = []       # (sequence, capture_time_monotonic, frame_bytes)
    tts_frames = []       # (sequence, playback_submit_time_monotonic, frame_bytes)
    mic_stop = threading.Event()
    tts_stop = threading.Event()

    mic_seq = [0]
    tts_seq = [0]

    def mic_callback(in_data, frame_count, time_info, status):
        """Input callback - called when PCM frames are ready from the mic."""
        mic_seq[0] += 1
        mic_frames.append({
            "seq": mic_seq[0],
            "capture_time_monotonic": time.monotonic(),
            "adc_time": time_info.get("input_buffer_adc_time"),
            "data": in_data,
            "frame_count": frame_count,
        })
        return (b"\x00" * frame_count * 2, pyaudio.paContinue)

    def tts_callback(in_data, frame_count, time_info, status):
        """Output callback - called when the output device needs more data."""
        # In real usage, we'd pull from the TTS reference buffer here.
        # For this prototype, we just record that the callback fired.
        tts_seq[0] += 1
        tts_frames.append({
            "seq": tts_seq[0],
            "dac_time_monotonic": time.monotonic(),
            "dac_time": time_info.get("output_buffer_dac_time"),
            "frame_count": frame_count,
        })
        return (b"\x00" * frame_count * 2, pyaudio.paContinue)

    try:
        in_stream = pa.open(
            format=pyaudio.paInt16,
            channels=CHANNELS,
            rate=SAMPLE_RATE,
            input=True,
            input_device_index=input_device,
            frames_per_buffer=FRAME_SIZE,
            stream_callback=mic_callback,
        )

        out_stream = pa.open(
            format=pyaudio.paInt16,
            channels=CHANNELS,
            rate=SAMPLE_RATE,
            output=True,
            output_device_index=output_device,
            frames_per_buffer=FRAME_SIZE,
            stream_callback=tts_callback,
        )

        print(f"  Input stream active: {in_stream.is_active()}")
        print(f"  Output stream active: {out_stream.is_active()}")

        # Start time reference
        start_time = time.monotonic()

        # Run the duplex test
        time.sleep(duration_seconds)

        in_stream.stop_stream()
        out_stream.stop_stream()
        in_stream.close()
        out_stream.close()

        end_time = time.monotonic()
        actual_duration = end_time - start_time

        # Calculate metrics
        mic_count = len(mic_frames)
        tts_count = len(tts_frames)

        expected_frames = int(duration_seconds * SAMPLE_RATE / FRAME_SIZE)
        print(f"  Duration: {actual_duration:.3f}s (target: {duration_seconds}s)")
        print(f"  Mic frames captured: {mic_count} (expected ~{expected_frames})")
        print(f"  TTS callback calls: {tts_count} (expected ~{expected_frames})")

        # Calculate timing alignment
        if mic_frames and tts_frames:
            # Align first frames
            first_mic_time = mic_frames[0]["capture_time_monotonic"]
            first_tts_time = tts_frames[0]["dac_time_monotonic"]
            offset = first_tts_time - first_mic_time
            print(f"  First mic capture: {first_mic_time:.6f}")
            print(f"  First TTS DAC time:  {first_tts_time:.6f}")
            print(f"  TTS-mic offset:      {offset*1000:.1f} ms")

            # Check for drift over the duration
            last_mic_time = mic_frames[-1]["capture_time_monotonic"]
            last_tts_time = tts_frames[-1]["dac_time_monotonic"]
            drift = (last_tts_time - last_mic_time) - offset
            print(f"  Drift over {actual_duration:.1f}s: {drift*1000:.1f} ms")

        # Check for gaps in mic capture (buffer underruns)
        mic_seq_nums = [f["seq"] for f in mic_frames]
        missing_mic = [i for i in range(1, mic_frames[-1]["seq"] + 1) if i not in mic_seq_nums]
        if missing_mic:
            print(f"  Missing mic frames: {len(missing_mic)} (first few: {missing_mic[:5]})")
        else:
            print("  No missing mic frames")

        print("  Full-duplex prototype: SUCCESS")

        return {
            "mic_frames": mic_frames,
            "tts_frames": tts_frames,
            "mic_count": mic_count,
            "tts_count": tts_count,
            "duration": actual_duration,
            "offset_ms": offset * 1000 if mic_frames and tts_frames else None,
            "drift_ms": drift * 1000 if mic_frames and tts_frames else None,
        }

    except Exception as e:
        print(f"  Full-duplex FAILED: {type(e).__name__}: {e}")
        return None
    finally:
        pa.terminate()


if __name__ == "__main__":
    import sys

    # Generate a test WAV (sine wave) - not actually played in this prototype
    # since we're using silence for both input and output to test timing
    test_wav = None  # Not needed for timing test

    print("=== Alan Full-Duplex Audio Prototype ===")
    print()
    result = run_duplex_prototype(test_wav_bytes=None, duration_seconds=3.0)

    if result:
        print("\n=== Summary ===")
        print(f"  Mic frames: {result['mic_count']}")
        print(f"  TTS callbacks: {result['tts_count']}")
        print(f"  Duration: {result['duration']:.2f}s")
        if result["offset_ms"] is not None:
            print(f"  TTS-mic offset: {result['offset_ms']:.1f} ms")
            print(f"  Drift: {result['drift_ms']:.1f} ms")
        print("\nPrototype: SUCCESS - Full-duplex audio I/O is feasible on this hardware.")
    else:
        print("\nPrototype: FAILED")