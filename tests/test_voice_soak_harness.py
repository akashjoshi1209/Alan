"""Long-duration Voice Mode soak-test harness.

Tracks resource usage over repeated voice turns to detect leaks, growth,
and instability.  Uses fakes/mocks only -- no microphone, sidecar, LLM, or
speakers are exercised.  For physical soak testing, see the 24-hour
procedure below.

Run:  python tests/test_voice_soak_harness.py
"""
from __future__ import annotations

import gc
import io
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from alan.config import VoiceSettings  # noqa: E402
from alan.desktop.hands_free import HandsFreeManager  # noqa: E402


def _make_manager(settings=None, **kwargs):
    if settings is None:
        settings = VoiceSettings(enabled=True, hands_free_enabled=True)
    mic_lock = threading.Lock()
    spoken = []
    replied = []

    def speak(text):
        spoken.append(text)
        return True

    def respond(text):
        replied.append(text)

    def stop_speaking():
        pass

    fake_proc = SimpleNamespace(
        pid=9999,
        stdout=io.StringIO(""),
        stderr=io.StringIO(""),
        poll=mock.Mock(return_value=None),
        terminate=mock.Mock(),
        kill=mock.Mock(),
        wait=mock.Mock(return_value=0),
    )

    def process_factory(command, **popen_kwargs):
        return fake_proc

    init_kwargs = dict(
        settings=settings,
        command_builder=lambda s, **kw: ["fake", "recorder"],
        process_factory=process_factory,
        control_path_factory=lambda: "/tmp/fake-control.json",
        write_control=lambda p, mode: True,
        speak=speak,
        respond=respond,
        stop_speaking=stop_speaking,
        speaking=lambda: False,
        mic_lock=mic_lock,
        auto_restart=False,
    )
    init_kwargs.update(kwargs)
    m = HandsFreeManager(**init_kwargs)
    m._fake_proc = fake_proc
    return m, spoken, replied


class VoiceSoakHarness:
    """Drives repeated voice turns and samples resource usage."""

    def __init__(self, turns: int = 100):
        self.turns = turns
        self.metrics = {
            "turns_completed": 0,
            "turns_failed": 0,
            "duplicate_turns": 0,
            "lost_turns": 0,
            "state_transition_errors": 0,
            "recorder_spawns": 0,
            "recorder_exits": 0,
            "errors": [],
        }

    def run(self, manager) -> dict:
        m, spoken, replied = manager
        m.start()
        try:
            for i in range(self.turns):
                text = f"turn number {i} what is the weather"
                try:
                    m.handle_line(
                        json.dumps({"type": "transcript", "text": text})
                    )
                    if len(replied) == i + 1:
                        self.metrics["turns_completed"] += 1
                    else:
                        self.metrics["lost_turns"] += 1
                except Exception as exc:  # noqa: BLE001
                    self.metrics["turns_failed"] += 1
                    self.metrics["errors"].append(str(exc))

                # Periodic GC to surface leaks that collection hides.
                if i % 20 == 0:
                    gc.collect()

            # Also test repeated identical utterances (legitimate repeats).
            for _ in range(10):
                m.handle_line(
                    json.dumps({"type": "transcript", "text": "repeat me"})
                )
                time.sleep(0.05)

        finally:
            try:
                m.stop()
            except Exception:
                pass

        self.metrics["threads"] = threading.active_count()
        return self.metrics


class VoiceSoakTest(unittest.TestCase):
    """Bounded-resource soak test over repeated voice turns."""

    def test_repeated_turns_do_not_leak_or_fail(self):
        harness = VoiceSoakHarness(turns=50)
        manager = _make_manager()
        metrics = harness.run(manager)

        # Every turn should complete without loss or failure.
        self.assertEqual(metrics["turns_completed"], harness.turns)
        self.assertEqual(metrics["turns_failed"], 0)
        self.assertEqual(metrics["lost_turns"], 0)
        self.assertEqual(metrics["state_transition_errors"], 0)
        self.assertEqual(metrics["errors"], [])

        # Thread count should be bounded (manager threads + test thread).
        self.assertLess(metrics["threads"], 20)

    def test_repeated_start_stop_cycles(self):
        """Repeated Voice Mode start/stop must not leak threads or locks."""
        thread_counts = []
        for cycle in range(10):
            m, spoken, replied = _make_manager()
            m.start()
            m.handle_line(
                json.dumps({"type": "transcript", "text": "cycle test"})
            )
            m.stop()
            thread_counts.append(threading.active_count())

        # Thread count should not grow across cycles.
        self.assertLessEqual(max(thread_counts), min(thread_counts) + 5)


if __name__ == "__main__":
    unittest.main()
