"""Investigate PyAudio/PortAudio capabilities for full-duplex audio.

This script runs in the whisper sidecar Python interpreter (env\whisper\python)
which has PyAudio installed.
"""

import pyaudio
import time


def main():
    pa = pyaudio.PyAudio()

    print("=== PyAudio Version Info ===")
    print(f"PyAudio module: {pyaudio.__version__ if hasattr(pyaudio, '__version__') else 'unknown'}")
    print(f"Host API count: {pa.get_host_api_count()}")

    # List host APIs
    for i in range(pa.get_host_api_count()):
        info = pa.get_host_api_info_by_index(i)
        print(f"\nHost API {i}: {info.get('name')}")
        print(f"  Device count: {info.get('deviceCount')}")
        print(f"  Default input device: {info.get('defaultInputDevice')}")
        print(f"  Default output device: {info.get('defaultOutputDevice')}")

    # List devices
    print("\n=== Device List ===")
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        print(f"  [{i}] {d.get('name')}")
        print(f"      Host API: {d.get('hostApi')}")
        print(f"      Max input channels: {d.get('maxInputChannels')}")
        print(f"      Max output channels: {d.get('maxOutputChannels')}")
        print(f"      Default sample rate: {d.get('defaultSampleRate')}")

    # Test full-duplex: try opening input and output streams simultaneously
    print("\n=== Full-Duplex Test ===")

    # Find a suitable input and output device
    input_device = None
    output_device = None
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        if d.get('maxInputChannels', 0) > 0 and input_device is None:
            input_device = i
        if d.get('maxOutputChannels', 0) > 0 and output_device is None:
            output_device = i
        if input_device is not None and output_device is not None:
            break

    if input_device is None:
        print("  No input device found!")
        return
    if output_device is None:
        print("  No output device found!")
        return

    print(f"  Using input device {input_device}: {pa.get_device_info_by_index(input_device).get('name')}")
    print(f"  Using output device {output_device}: {pa.get_device_info_by_index(output_device).get('name')}")

    # Try opening both streams simultaneously with callback
    in_data = []
    out_data = []
    stop_event = threading.Event()

    def input_callback(in_data_bytes, frame_count, time_info, status):
        in_data.append((frame_count, time.monotonic(), time_info, status))
        return (b"\x00" * frame_count * 2, pyaudio.paContinue)

    def output_callback(in_data_bytes, frame_count, time_info, status):
        out_data.append((frame_count, time.monotonic(), time_info, status))
        return (b"\x00" * frame_count * 2, pyaudio.paContinue)

    try:
        in_stream = pa.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=16000,
            input=True,
            input_device_index=input_device,
            frames_per_buffer=1024,
            stream_callback=input_callback,
        )

        out_stream = pa.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=16000,
            output=True,
            output_device_index=output_device,
            frames_per_buffer=1024,
            stream_callback=output_callback,
        )

        print(f"  Input stream active: {in_stream.is_active()}")
        print(f"  Output stream active: {out_stream.is_active()}")

        # Run for 1 second
        time.sleep(1.0)

        in_stream.stop_stream()
        out_stream.stop_stream()
        in_stream.close()
        out_stream.close()

        print(f"  Input callback calls: {len(in_data)}")
        print(f"  Output callback calls: {len(out_data)}")
        if in_data:
            print(f"  First input callback: frames={in_data[0][0]}, time={in_data[0][1]:.4f}")
        if out_data:
            print(f"  First output callback: frames={out_data[0][0]}, time={out_data[0][1]:.4f}")
        print("  Full-duplex: SUCCESS")

    except Exception as e:
        print(f"  Full-duplex FAILED: {type(e).__name__}: {e}")

    pa.terminate()


if __name__ == "__main__":
    import threading

    main()
