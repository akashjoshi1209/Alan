"""Headless tests for Neon's always-listening hands-free voice mode.

No microphone, sidecar, model, or real HTTP process is used. The recorder
subprocess and the assistant response path are injected as fakes; the UI and
startup contracts are checked against the shipped source files.
"""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from alan.config import VoiceSettings  # noqa: E402
from alan.desktop import neon_server as ns  # noqa: E402
from alan.desktop.hands_free import (  # noqa: E402
    ACKNOWLEDGEMENT,
    HandsFreeManager,
    HandsFreeStateMachine,
    parse_transcript_line,
)
from alan.desktop.neon_server import NeonHandler  # noqa: E402


class _FakeHandler:
    """Minimal BaseHTTPRequestHandler stand-in: no sockets are opened."""

    def __init__(self, path: str, body: bytes = b""):
        self.path = path
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.headers = {"Content-Length": str(len(body))}
        self.status = None

    def send_response(self, code, *_args):
        self.status = code

    def send_header(self, _key, _value):
        pass

    def end_headers(self):
        pass

    def body_json(self) -> dict:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class _FakeProcess:
    """Enough of Popen for the manager's stdout/stderr pump threads."""

    def __init__(self):
        self.pid = 4242
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.poll = mock.Mock(return_value=None)
        self.terminate = mock.Mock()
        self.kill = mock.Mock()
        self.wait = mock.Mock(return_value=0)


class _BlockingExitProcess(_FakeProcess):
    """Recorder that stays alive until a test releases its exit event."""

    def __init__(self):
        super().__init__()
        self.exit_event = threading.Event()
        self.wait = mock.Mock(side_effect=self._wait)

    def _wait(self, timeout=None):
        deadline = time.monotonic() + (timeout or 5.0)
        while time.monotonic() < deadline:
            if self.exit_event.wait(0.01):
                return 0
        raise subprocess.TimeoutExpired("wait", timeout)


class HandsFreeStateMachineTest(unittest.TestCase):
    def test_bare_wake_enables_and_asks_for_acknowledgement(self):
        machine = HandsFreeStateMachine()
        decision = machine.decide("Alan, wake up.")

        self.assertEqual(decision.kind, "wake")
        self.assertEqual(decision.text, "")
        self.assertTrue(machine.is_active())

    def test_same_breath_command_is_preserved(self):
        machine = HandsFreeStateMachine()
        decision = machine.decide("ALAN WAKE UP! what time is it?")

        self.assertEqual(decision.kind, "wake")
        self.assertEqual(decision.text, "what time is it?")

    def test_active_utterance_is_a_command(self):
        machine = HandsFreeStateMachine()
        machine.decide("Alan, wake up")
        decision = machine.decide("turn on the kitchen light")

        self.assertEqual(decision.kind, "command")
        self.assertEqual(decision.text, "turn on the kitchen light")

    def test_off_phrases_disable_and_stop_speech(self):
        for phrase in ("Alan, go to sleep", "Alan stop listening"):
            with self.subTest(phrase=phrase):
                machine = HandsFreeStateMachine()
                machine.activate()
                decision = machine.decide(phrase.upper() + ".")

                self.assertEqual(decision.kind, "off")
                self.assertTrue(decision.stop_speech)
                self.assertFalse(machine.is_active())

    def test_ordinary_speech_during_playback_is_ignored(self):
        machine = HandsFreeStateMachine()
        machine.activate()

        ignored = machine.decide("this is only the radio", speaking=True)
        self.assertEqual(ignored.kind, "ignore")

        wake = machine.decide("Alan, wake up and stop", speaking=True)
        self.assertEqual(wake.kind, "wake")
        self.assertTrue(wake.stop_speech)

    def test_speech_before_wake_is_ignored(self):
        machine = HandsFreeStateMachine()
        self.assertEqual(machine.decide("hello there").kind, "ignore")


class TranscriptLineTest(unittest.TestCase):
    def test_final_transcript_line_is_parsed(self):
        payload = parse_transcript_line(
            json.dumps({"type": "transcript", "text": "hello Alan", "peak": 900})
        )
        self.assertEqual(payload, {"type": "transcript", "text": "hello Alan", "peak": 900})

    def test_diagnostics_and_malformed_lines_are_not_transcripts(self):
        self.assertIsNone(parse_transcript_line("level: peak=5 threshold=500"))
        self.assertIsNone(parse_transcript_line("{not json"))
        self.assertIsNone(parse_transcript_line(json.dumps({"type": "status"})))


class HandsFreeManagerTest(unittest.TestCase):
    def _manager(self, *, enabled=True, hands_free=True, speaking=False,
                 process_factory=None, auto_restart=False,
                 max_restarts=3, stable_run_seconds=60.0,
                 stop_wait_seconds=0.5, dedup_window_seconds=2.0):
        settings = VoiceSettings(enabled=enabled, hands_free_enabled=hands_free)
        mic_lock = threading.Lock()
        process = _FakeProcess()
        spoken: list[str] = []
        replied: list[str] = []
        stopped: list[bool] = []
        controls: list[tuple[str, str]] = []

        manager = HandsFreeManager(
            settings=settings,
            command_builder=lambda _settings, **_kwargs: ["recorder", "--continuous"],
            process_factory=process_factory or (
                lambda *_args, **_kwargs: process
            ),
            control_path_factory=lambda: "hands-free-control.json",
            write_control=lambda path, mode: controls.append((path, mode)),
            speak=spoken.append,
            respond=lambda text: replied.append(text),
            stop_speaking=lambda: stopped.append(True),
            speaking=lambda: speaking,
            mic_lock=mic_lock,
            auto_restart=auto_restart,
            health_interval=0.01,
            restart_delay=0.01,
            max_restarts=max_restarts,
            stable_run_seconds=stable_run_seconds,
            stop_wait_seconds=stop_wait_seconds,
            dedup_window_seconds=dedup_window_seconds,
        )
        return manager, mic_lock, process, spoken, replied, stopped, controls

    def test_disabled_setting_refuses_to_take_the_microphone(self):
        manager, mic_lock, _process, _spoken, _replied, _stopped, _controls = (
            self._manager(hands_free=False)
        )
        ok, note = manager.start()

        self.assertFalse(ok)
        self.assertIn("hands-free is off", note.lower())
        self.assertTrue(mic_lock.acquire(blocking=False))
        mic_lock.release()

    def test_start_owns_the_microphone_and_reports_running(self):
        manager, mic_lock, process, _spoken, _replied, _stopped, _controls = (
            self._manager()
        )
        ok, _note = manager.start()
        self.addCleanup(manager.stop)

        self.assertTrue(ok)
        self.assertTrue(manager.owns_mic())
        self.assertFalse(mic_lock.acquire(blocking=False))
        status = manager.status()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["running"])

        process.poll.return_value = 1
        self.assertFalse(manager.status()["running"])

    def test_wake_with_command_does_not_add_an_acknowledgement(self):
        manager, *_rest, spoken, replied, _stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({
            "type": "transcript", "text": "Alan wake up, what time is it?",
        }))

        self.assertEqual(replied, ["what time is it?"])
        self.assertEqual(spoken, [])

    def test_bare_wake_says_the_acknowledgement_and_stays_on(self):
        manager, *_rest, spoken, replied, _stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "Alan wake up"}))

        self.assertEqual(spoken, [ACKNOWLEDGEMENT])
        self.assertEqual(replied, [])
        self.assertTrue(manager.status()["enabled"])

    def test_status_reports_last_wake_decision_for_live_diagnosis(self):
        manager, *_rest, _spoken, _replied, _stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "Alan wake up"}))

        status = manager.status()
        self.assertEqual(status["last_transcript"], "Alan wake up")
        self.assertEqual(status["last_decision"], "wake")
        self.assertEqual(status["last_action"], "acknowledgement")
        self.assertEqual(status["last_error"], "")

    def test_handle_line_logs_transcript_decision_and_action(self):
        manager, *_rest, _spoken, _replied, _stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)

        with self.assertLogs("alan.desktop.hands_free", level="INFO") as logs:
            manager.handle_line(json.dumps({"type": "transcript", "text": "Alan wake up"}))

        joined = "\n".join(logs.output)
        self.assertIn("transcript: Alan wake up", joined)
        self.assertIn("decision=wake", joined)
        self.assertIn("action=acknowledgement", joined)

    def test_speak_failure_is_surfaced_in_status(self):
        manager, *_rest, _spoken, _replied, _stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)
        manager._speak = lambda _text: (_ for _ in ()).throw(RuntimeError("no audio"))

        manager.handle_line(json.dumps({"type": "transcript", "text": "Alan wake up"}))

        status = manager.status()
        self.assertEqual(status["last_action"], "acknowledgement-failed")
        self.assertIn("no audio", status["last_error"])

    def test_transcript_arriving_during_stop_does_not_leave_mode_enabled(self):
        manager, *_rest, _spoken, _replied, _stopped, _controls = self._manager()
        manager.start()

        def late_transcript(_process):
            manager.handle_line(
                json.dumps({"type": "transcript", "text": "Alan wake up"})
            )

        manager._wait_for_recorder_exit = late_transcript
        ok, note = manager.stop()

        self.assertTrue(ok)
        self.assertEqual(note, "hands-free stopped")
        status = manager.status()
        self.assertFalse(status["enabled"])
        self.assertFalse(status["running"])

    def test_active_commands_and_barge_in_gate(self):
        manager, *_rest, spoken, replied, stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)
        manager.handle_line(json.dumps({"type": "transcript", "text": "Alan wake up"}))

        manager.handle_line(json.dumps({"type": "transcript", "text": "play some music"}))
        self.assertEqual(replied, ["play some music"])

        manager._speaking = lambda: True  # injected playback state changed
        manager.handle_line(json.dumps({"type": "transcript", "text": "ignored noise"}))
        self.assertEqual(replied, ["play some music"])

        manager.handle_line(json.dumps({"type": "transcript", "text": "Alan, stop listening"}))
        self.assertTrue(stopped)
        self.assertFalse(manager.status()["enabled"])
        self.assertFalse(manager.owns_mic())

    def test_ambient_speech_after_start_is_a_command(self):
        manager, _mic_lock, _process, _spoken, replied, _stopped, _controls = (
            self._manager()
        )
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({
            "type": "transcript", "text": "play some music",
        }))

        # Once Voice Mode is active, any finalised transcript is a command --
        # no wake phrase is required between turns.
        self.assertEqual(replied, ["play some music"])

    def test_second_utterance_without_wake_phrase(self):
        """A second ordinary utterance is dispatched without a new wake phrase."""
        manager, *_rest, spoken, replied, _stopped, _controls = self._manager()
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "turn on the light"}))
        self.assertEqual(replied, ["turn on the light"])

        manager.handle_line(json.dumps({"type": "transcript", "text": "what time is it"}))
        self.assertEqual(replied, ["turn on the light", "what time is it"])

    def test_identical_phrase_in_separate_turn_is_accepted(self):
        """The same phrase spoken again after the dedup window is a new turn."""
        manager, *_rest, _spoken, replied, _stopped, _controls = self._manager(
            dedup_window_seconds=0.05,
        )
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "repeat me"}))
        self.assertEqual(replied, ["repeat me"])

        time.sleep(0.1)
        manager.handle_line(json.dumps({"type": "transcript", "text": "repeat me"}))
        self.assertEqual(replied, ["repeat me", "repeat me"])

    def test_duplicate_transcript_within_window_is_suppressed(self):
        """An identical transcript within the dedup window is not dispatched twice."""
        manager, *_rest, _spoken, replied, _stopped, _controls = self._manager(
            dedup_window_seconds=2.0,
        )
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "say this once"}))
        self.assertEqual(replied, ["say this once"])

        manager.handle_line(json.dumps({"type": "transcript", "text": "say this once"}))
        self.assertEqual(replied, ["say this once"])

    def test_stale_transcript_cannot_enter_new_session(self):
        """After stop/start, a previously dispatched transcript is not treated
        as a duplicate of a new identical utterance."""
        manager, *_rest, _spoken, replied, _stopped, _controls = self._manager(
            dedup_window_seconds=2.0,
        )
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "hello Alan"}))
        self.assertEqual(replied, ["hello Alan"])

        manager.stop()
        # New session: same phrase should be dispatched again, not suppressed.
        manager.start()
        self.addCleanup(manager.stop)

        manager.handle_line(json.dumps({"type": "transcript", "text": "hello Alan"}))
        self.assertEqual(replied, ["hello Alan", "hello Alan"])

    def test_stop_cancels_playback_and_releases_the_microphone(self):
        manager, mic_lock, process, _spoken, _replied, stopped, controls = self._manager()
        manager.start()

        ok, _note = manager.stop()

        self.assertTrue(ok)
        self.assertTrue(stopped)
        self.assertEqual([mode for _path, mode in controls], ["stop"])
        process.terminate.assert_not_called()
        self.assertTrue(mic_lock.acquire(blocking=False))
        mic_lock.release()
        self.assertFalse(manager.owns_mic())

    def test_stop_keeps_mic_lock_until_the_recorder_exits(self):
        process = _BlockingExitProcess()
        manager, mic_lock, _process, _spoken, _replied, _stopped, controls = (
            self._manager(process_factory=lambda *_args, **_kwargs: process)
        )
        self.assertTrue(manager.start()[0])

        result: dict[str, object] = {}

        def do_stop():
            ok, note = manager.stop()
            result["ok"] = ok
            result["note"] = note

        thread = threading.Thread(target=do_stop)
        thread.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not controls:
            time.sleep(0.01)

        self.assertTrue(controls)
        self.assertTrue(mic_lock.locked())
        self.assertTrue(manager.owns_mic())

        process.exit_event.set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result["ok"])
        self.assertFalse(mic_lock.locked())
        self.assertFalse(manager.owns_mic())

    def test_dead_recorder_releases_the_microphone_on_next_start(self):
        dead = _FakeProcess()
        dead.poll.return_value = 1
        live = _FakeProcess()
        processes = iter([dead, live])
        manager, mic_lock, _process, *_rest = self._manager(
            process_factory=lambda *_args, **_kwargs: next(processes)
        )
        self.assertTrue(manager.start()[0])

        # The recorder died on its own. A second start must not report a
        # phantom "microphone is already in use" because of the leaked lock.
        ok, note = manager.start()
        self.addCleanup(manager.stop)

        self.assertTrue(ok, note)
        self.assertTrue(manager.owns_mic())
        self.assertTrue(mic_lock.locked())

    def test_exited_recorder_is_restarted_while_enabled(self):
        dead = _FakeProcess()
        dead.poll.return_value = 1
        live = _FakeProcess()
        processes = iter([dead, live])
        manager, *_rest = self._manager(
            process_factory=lambda *_args, **_kwargs: next(processes),
            auto_restart=True,
        )
        self.assertTrue(manager.start()[0])

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and manager._process is not live:
            time.sleep(0.01)
        self.addCleanup(manager.stop)

        self.assertIs(manager._process, live)
        self.assertTrue(manager.status()["running"])
        self.assertTrue(manager.owns_mic())

    def test_repeated_recorder_exits_are_all_recovered(self):
        dead1 = _FakeProcess()
        dead1.poll.return_value = 1
        dead2 = _FakeProcess()
        dead2.poll.return_value = 1
        live = _FakeProcess()
        processes = iter([dead1, dead2, live])
        manager, *_rest = self._manager(
            process_factory=lambda *_args, **_kwargs: next(processes),
            auto_restart=True,
        )
        self.assertTrue(manager.start()[0])

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and manager._process is not live:
            time.sleep(0.01)
        self.addCleanup(manager.stop)

        self.assertIs(manager._process, live)
        self.assertTrue(manager.status()["running"])
        self.assertTrue(manager.owns_mic())

    def test_short_lived_recorder_failures_are_capped(self):
        created: list[_FakeProcess] = []

        def always_dead(*_args, **_kwargs):
            process = _FakeProcess()
            process.poll.return_value = 1
            created.append(process)
            return process

        manager, *_rest = self._manager(
            process_factory=always_dead,
            auto_restart=True,
            max_restarts=2,
            stable_run_seconds=60.0,
        )
        self.assertTrue(manager.start()[0])

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(created) < 3:
            time.sleep(0.01)
        time.sleep(0.1)
        self.addCleanup(manager.stop)

        # Initial attempt plus two retries, then a stable disabled state. A
        # recorder with no microphone must not spawn a new process forever.
        self.assertEqual(len(created), 3)
        status = manager.status()
        self.assertFalse(status["enabled"])
        self.assertFalse(status["running"])
        self.assertIn("repeated recorder failures", status["note"].lower())

    def test_stop_prevents_auto_restart(self):
        dead = _FakeProcess()
        dead.poll.return_value = 1
        processes = iter([dead])
        manager, *_rest = self._manager(
            process_factory=lambda *_args, **_kwargs: next(processes),
            auto_restart=True,
        )
        self.assertTrue(manager.start()[0])
        self.assertTrue(manager.stop()[0])

        time.sleep(0.1)
        self.assertFalse(manager.status()["enabled"])
        self.assertFalse(manager.owns_mic())


class HandsFreeRoutesTest(unittest.TestCase):
    def setUp(self):
        self.manager = mock.Mock()
        self.manager.status.return_value = {
            "enabled": True, "running": True, "awake": False, "note": "listening",
        }
        patcher = mock.patch.object(ns, "hands_free", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_get_status(self):
        handler = _FakeHandler("/api/hands-free/status")
        NeonHandler.do_GET(handler)

        self.assertEqual(handler.status, 200)
        payload = handler.body_json()
        self.assertTrue(payload["enabled"])
        self.assertTrue(payload["running"])

    def test_start_and_stop_routes(self):
        self.manager.start.return_value = (True, "started")
        start = _FakeHandler("/api/hands-free/start", b"{}")
        NeonHandler.do_POST(start)
        self.assertEqual(start.status, 200)
        self.assertTrue(start.body_json()["ok"])
        self.manager.start.assert_called_once_with()

        self.manager.stop.return_value = (True, "stopped")
        stop = _FakeHandler("/api/hands-free/stop", b"{}")
        NeonHandler.do_POST(stop)
        self.assertEqual(stop.status, 200)
        self.assertTrue(stop.body_json()["ok"])
        self.manager.stop.assert_called_once_with()

    def test_manual_listen_is_rejected_while_hands_free_owns_the_mic(self):
        self.manager.owns_mic.return_value = True
        settings = SimpleNamespace(voice=VoiceSettings(enabled=True))
        patchers = [
            mock.patch.object(NeonHandler, "alan", object()),
            mock.patch.object(ns, "load_settings", return_value=settings),
            mock.patch("alan.voice.ready", return_value=(True, "ready")),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        listen_patcher = mock.patch("alan.voice.listen_via_recorder")
        listen = listen_patcher.start()
        self.addCleanup(listen_patcher.stop)

        handler = _FakeHandler("/api/voice/listen", b"{}")
        NeonHandler.do_POST(handler)

        self.assertEqual(handler.status, 409)
        payload = handler.body_json()
        self.assertTrue(payload["conflict"])
        self.assertIn("hands-free", payload["error"])
        listen.assert_not_called()


class HandsFreeStartupRaceTest(unittest.TestCase):
    """The launcher replaces the whisper sidecar; do not mic into the old one."""

    def test_waits_for_the_new_sidecar_before_opening_the_microphone(self):
        from alan.desktop import window_neon as wn

        with tempfile.TemporaryDirectory() as tmp:
            header = "2026-11-30 00:00:00 sidecar start\n"
            log_path = Path(tmp) / "whisper-sidecar.log"
            log_path.write_text(header, encoding="utf-8")
            fake_self = SimpleNamespace(
                _voice_proc=SimpleNamespace(poll=lambda: None),
                _voice_sidecar_log_path=log_path,
                _voice_sidecar_log_offset=len(header.encode("utf-8")),
            )
            fake_self._wait_for_voice_sidecar_ready = (
                lambda: wn.AlanNeonWindow._wait_for_voice_sidecar_ready(fake_self)
            )
            manager = mock.Mock()

            def start_manager():
                self.assertIn(
                    "whisper sidecar ready", log_path.read_text(encoding="utf-8")
                )
                return True, "started"

            def voice_ready(_settings):
                return True, "ready"

            def publish_ready(_seconds):
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(
                        "2026-11-30 00:00:01 whisper sidecar ready "
                        "pid=4242 port=8181\n"
                    )

            manager.start.side_effect = start_manager
            settings = VoiceSettings(enabled=True, hands_free_enabled=True)
            patchers = [
                mock.patch.object(wn, "SIDECAR_READY_TIMEOUT", 2.0),
                mock.patch.object(wn, "SIDECAR_READY_POLL", 0.01),
                mock.patch("alan.voice.ready", side_effect=voice_ready),
                mock.patch.object(wn.time, "sleep", side_effect=publish_ready),
            ]
            for patcher in patchers:
                patcher.start()
                self.addCleanup(patcher.stop)

            wn.AlanNeonWindow._start_hands_free_when_ready(
                fake_self, settings, manager
            )

            manager.start.assert_called_once_with()


class HandsFreeWiringTest(unittest.TestCase):
    def test_config_enables_hands_free_by_default_in_this_install(self):
        settings = (ROOT / "config" / "settings.toml").read_text(encoding="utf-8")
        self.assertIn("hands_free_enabled = true", settings)

    def test_ui_has_a_voice_mode_toggle_and_status(self):
        html = (ROOT / "src" / "alan" / "desktop" / "resources" / "neon"
                / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="voiceModeBtn"', html)
        self.assertIn('id="voiceModeStatus"', html)
        self.assertIn('id="voiceModePartial"', html)
        self.assertIn('id="voiceMicDevice"', html)
        self.assertIn('id="voiceMicTestBtn"', html)
        self.assertIn('id="voiceMicMuteBtn"', html)
        self.assertIn("/api/hands-free/status", html)
        self.assertIn("/api/hands-free/start", html)
        self.assertIn("/api/hands-free/stop", html)

    def test_window_starts_and_stops_hands_free(self):
        source = (ROOT / "src" / "alan" / "desktop" / "window_neon.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("def _start_hands_free", source)
        self.assertIn("def _stop_hands_free", source)
        self.assertIn("self._start_hands_free()", source)
        self.assertIn("self._stop_hands_free()", source)


if __name__ == "__main__":
    unittest.main()
