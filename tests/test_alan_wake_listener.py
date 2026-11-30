"""Tests for the standalone wake phrase listener that starts Alan off-state.

The listener runs independently of the desktop app. It owns the microphone only
while Alan is closed, and a fresh ``Alan, wake up`` is the only thing allowed to
launch him. It must never be a watchdog that relaunches a closed Alan by itself.
"""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alan import wake_listener as wl
from alan.config import VoiceSettings


class _FakeRecorder:
    """Small Popen stand-in used by the listener tests."""

    def __init__(self) -> None:
        self.pid = 4242
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.poll = mock.Mock(return_value=None)
        self.terminate = mock.Mock()
        self.wait = mock.Mock(return_value=0)


class WakePhraseTests(unittest.TestCase):
    def test_wake_phrase_is_case_and_punctuation_insensitive(self) -> None:
        for text in (
            "Alan, wake up.",
            "alan wake up",
            "ALAN WAKE UP!",
            "Alan, wake up and tell me the time",
        ):
            with self.subTest(text=text):
                self.assertTrue(wl.is_wake_phrase(text))

    def test_off_phrase_and_partial_wake_are_not_launch_phrases(self) -> None:
        for text in ("wake up", "Alan, go to sleep", "Alan, stop listening", ""):
            with self.subTest(text=text):
                self.assertFalse(wl.is_wake_phrase(text))


class WakeListenerTests(unittest.TestCase):
    def _listener(self, *, alan_running=lambda: False, launch_alan=None,
                  clock=None, recorder=None, control_writes=None, settings=None):
        if settings is None:
            settings = VoiceSettings(
                enabled=True, hands_free_enabled=True, model="small.pt"
            )
        if launch_alan is None:
            launch_alan = mock.Mock(return_value=True)
        control_writes = control_writes if control_writes is not None else []
        recorder = recorder if recorder is not None else _FakeRecorder()

        listener = wl.WakeListener(
            settings=settings,
            config=wl.WakeListenerConfig(
                poll_interval=0.01,
                sidecar_wait_seconds=0.01,
                launch_timeout_seconds=30.0,
                launch_cooldown_seconds=10.0,
                stop_wait_seconds=0.1,
            ),
            recorder_factory=lambda *_args, **_kwargs: recorder,
            process_factory=mock.Mock(return_value=object()),
            alan_running=alan_running,
            launch_alan=launch_alan,
            voice_ready_fn=lambda _settings: (True, "ready"),
            monotonic=clock or (lambda: 100.0),
            control_path_factory=lambda: "wake.control",
            write_control=lambda path, mode: control_writes.append((path, mode)) or True,
        )
        return listener, launch_alan, recorder, control_writes

    def test_wake_phrase_launches_alan_when_he_is_closed(self) -> None:
        listener, launch, recorder, writes = self._listener()
        listener._queue.put("Alan, wake up.")

        listener.tick()

        launch.assert_called_once_with()
        self.assertEqual(writes, [("wake.control", "stop")])
        self.assertTrue(listener.launching)
        self.assertIn("Alan, wake up", listener.last_transcript)

    def test_recorder_transcript_stream_feeds_wake_decision(self) -> None:
        recorder = _FakeRecorder()
        recorder.stdout = io.StringIO(
            '{"type":"transcript","text":"Alan, wake up"}\n'
        )
        listener, launch, recorder, _writes = self._listener(recorder=recorder)

        listener._pump_stdout(recorder)
        listener.tick()

        launch.assert_called_once_with()
        self.assertEqual(listener.last_decision, "wake")

    def test_disabled_voice_never_starts_recorder_or_launcher(self) -> None:
        settings = VoiceSettings(enabled=False, hands_free_enabled=True, model="small.pt")
        listener, launch, _recorder, _writes = self._listener(settings=settings)
        listener._recorder = None

        listener.tick()

        launch.assert_not_called()
        self.assertIsNone(listener._recorder)
        self.assertEqual(listener.last_action, "voice-disabled")

    def test_ordinary_speech_does_not_launch_alan(self) -> None:
        listener, launch, _recorder, _writes = self._listener()
        listener._queue.put("the weather is nice today")

        listener.tick()

        launch.assert_not_called()
        self.assertEqual(listener.last_decision, "ignore")

    def test_wake_phrase_is_ignored_while_alan_is_running(self) -> None:
        listener, launch, _recorder, _writes = self._listener(
            alan_running=lambda: True,
        )
        listener._queue.put("Alan, wake up.")

        listener.tick()

        launch.assert_not_called()
        self.assertEqual(listener.last_decision, "alan-running")

    def test_one_wake_phrase_does_not_repeat_launch_during_cooldown(self) -> None:
        now = [100.0]
        listener, launch, _recorder, _writes = self._listener(clock=lambda: now[0])
        listener._queue.put("Alan, wake up.")
        listener.tick()
        self.assertEqual(launch.call_count, 1)

        # Alan has not answered yet and another final arrives from the same
        # utterance. It must not start a second launcher.
        now[0] += 1.0
        listener._queue.put("Alan, wake up.")
        listener.tick()

        self.assertEqual(launch.call_count, 1)
        self.assertEqual(listener.last_decision, "cooldown")

    def test_launch_wait_ends_when_alan_is_seen_running(self) -> None:
        running = [False]
        listener, launch, _recorder, _writes = self._listener(
            alan_running=lambda: running[0],
        )
        listener._queue.put("Alan, wake up.")
        listener.tick()
        self.assertTrue(listener.launching)

        running[0] = True
        listener.tick()

        self.assertFalse(listener.launching)
        launch.assert_called_once_with()

    def test_launch_wait_expires_instead_of_staying_paused_forever(self) -> None:
        now = [100.0]
        listener, launch, recorder, _writes = self._listener(clock=lambda: now[0])
        listener._queue.put("Alan, wake up.")
        listener.tick()
        self.assertTrue(listener.launching)

        now[0] += 31.0
        listener.tick()

        self.assertFalse(listener.launching)
        launch.assert_called_once_with()

    def test_startup_grace_defers_microphone_until_logon_launch_is_known(self) -> None:
        now = [100.0]
        running = [False]
        listener, _launch, _recorder, _writes = self._listener(
            clock=lambda: now[0],
            alan_running=lambda: running[0],
        )

        self.assertTrue(listener._startup_grace_active(102.0))
        running[0] = True
        self.assertFalse(listener._startup_grace_active(102.0))
        running[0] = False
        now[0] = 102.0
        self.assertFalse(listener._startup_grace_active(102.0))

    def test_no_transcript_never_launches_alan(self) -> None:
        listener, launch, _recorder, _writes = self._listener()

        for _ in range(5):
            listener.tick()

        launch.assert_not_called()

    def test_status_redacts_credential_shaped_transcripts(self) -> None:
        listener, _launch, _recorder, _writes = self._listener()
        listener._record(
            transcript="Alan wake up sk-abcdefghijklmnopqrstuvwxyz",
            decision="wake",
        )

        status = listener.status()

        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz", status["last_transcript"])
        self.assertIn("***", status["last_transcript"])

    def test_launcher_command_is_hidden_and_never_shells_out(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="alan-wake-launch-"))
        scripts = root / "scripts"
        scripts.mkdir()
        (scripts / "alan-desktop.ps1").write_text("# test launcher\n", encoding="utf-8")

        class _Process:
            poll = mock.Mock(return_value=None)

        process_factory = mock.Mock(return_value=_Process())
        ok = wl.launch_alan_desktop(root=root, process_factory=process_factory)

        self.assertTrue(ok)
        argv = process_factory.call_args.args[0]
        self.assertIn("alan-desktop.ps1", argv[-1])
        self.assertIn("-WindowStyle", argv)
        self.assertIn("Hidden", argv)
        self.assertFalse(process_factory.call_args.kwargs.get("shell", False))


if __name__ == "__main__":
    unittest.main()
