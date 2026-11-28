"""Phase 6 reliability source tests.

These tests are offline and non-physical. They verify read-only health
reporting, deterministic listener cleanup, and the supervisor's bounded
automatic-restart circuit breaker without starting processes, threads, ADB
commands, or camera/model calls.
"""

from __future__ import annotations

import threading
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from alan import supervisor
from alan.config import Settings
from alan.core.scheduler import Scheduler
from alan.tools.phone_transport import CollectorQueueFull, PhoneDisconnected, PhoneTransport
from alan.tools.vision import VisionTools


def _collector_payload(correlation_id: str, display_id: int = 27) -> dict[str, Any]:
    """Build one minimal valid collector payload for offline queue tests."""
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    bounds = {"left": 10, "top": 20, "right": 110, "bottom": 60}
    node = {
        "id": "n1",
        "text": "Continue",
        "content_description": "",
        "resource_id": "com.example:id/continue_button",
        "class_name": "android.widget.Button",
        "password": False,
        "clickable": True,
        "enabled": True,
        "focused": False,
        "scrollable": False,
        "bounds": bounds,
        "children": [],
    }
    observation = {
        "protocol_version": 1,
        "correlation_id": correlation_id,
        "captured_at": stamp,
        "display_id": display_id,
        "window_id": 101,
        "window_type": 1,
        "window_bounds": bounds,
        "display_width": 720,
        "display_height": 1280,
        "hierarchy": {
            "display_id": display_id,
            "correlation_id": correlation_id,
            "captured_at": stamp,
            "node_count": 1,
            "truncated": False,
            "root": node,
        },
        "association_status": "VERIFIED",
        "collector_status": "OK",
    }
    return {
        "protocol_version": 1,
        "correlation_id": correlation_id,
        "captured_at": stamp,
        "display_id": display_id,
        "display_width": 720,
        "display_height": 1280,
        "display_metrics_source": "DisplayManager",
        "windows_seen": [
            {
                "display_id": display_id,
                "window_id": 101,
                "window_type": 1,
                "root_available": True,
            }
        ],
        "observations": [observation],
        "association_status": "VERIFIED",
        "collector_status": "OK",
    }


class RuntimeReliabilityTest(unittest.TestCase):
    def test_close_invokes_trace_and_observer_unsubscribers_once(self) -> None:
        from alan.runtime import build_runtime

        trace_unsub = mock.Mock()
        observer_unsub = mock.Mock()
        with (
            mock.patch("alan.runtime.JsonlTrace.attach", return_value=trace_unsub),
            mock.patch(
                "alan.runtime.MemoryObserver.attach", return_value=observer_unsub
            ),
        ):
            runtime = build_runtime(
                Settings(),
                attach_trace=True,
                memory=mock.Mock(),
                register_tools=False,
            )
            runtime.close()
            runtime.close()

        trace_unsub.assert_called_once_with()
        observer_unsub.assert_called_once_with()

    def test_status_exposes_read_only_reliability_snapshot(self) -> None:
        from alan.runtime import build_runtime

        runtime = build_runtime(Settings(), register_tools=False)
        try:
            snapshot = runtime.status()["reliability"]
            self.assertFalse(snapshot["runtime_closed"])
            for key in (
                "scheduler",
                "phone_transport",
                "vision",
                "daemon",
                "supervisor",
            ):
                self.assertIn(key, snapshot)
            self.assertFalse(snapshot["daemon"]["available"])
            self.assertFalse(snapshot["supervisor"]["available"])
        finally:
            runtime.close()
        self.assertTrue(runtime._closed)


class SchedulerHealthTest(unittest.TestCase):
    def test_snapshot_counts_live_and_stale_workers(self) -> None:
        scheduler = object.__new__(Scheduler)
        scheduler._lock = threading.RLock()
        scheduler._thread = None
        scheduler.last_tick_at = "2026-11-23T00:00:00+00:00"
        scheduler.task_timeout = 30.0
        scheduler._alive = {
            "live": mock.Mock(is_alive=mock.Mock(return_value=True)),
            "stale": mock.Mock(is_alive=mock.Mock(return_value=False)),
        }

        snapshot = scheduler.health_snapshot()

        self.assertEqual(snapshot["tracked_workers"], 2)
        self.assertEqual(snapshot["live_workers"], 1)
        self.assertEqual(snapshot["stale_worker_records"], 1)
        self.assertFalse(snapshot["running"])


class PhoneTransportHealthTest(unittest.TestCase):
    def test_snapshot_reports_bounded_resource_counters(self) -> None:
        transport = PhoneTransport(adb_path="adb.exe")
        try:
            snapshot = transport.health_snapshot()
            self.assertEqual(snapshot["serial"], "QCAENF75C65P8SPB")
            self.assertFalse(snapshot["closed"])
            self.assertEqual(snapshot["active_processes"], 0)
            self.assertEqual(snapshot["queued_collector_payloads"], 0)
            self.assertGreater(snapshot["max_queued_collector_payloads"], 0)
            self.assertEqual(snapshot["dropped_collector_payloads"], 0)
        finally:
            transport.close()
        self.assertTrue(transport.health_snapshot()["closed"])


class VisionHealthTest(unittest.TestCase):
    def test_snapshot_does_not_capture_frame_or_call_model(self) -> None:
        tools = object.__new__(VisionTools)
        tools._preview_lock = threading.RLock()
        tools._preview_active = False
        tools._preview_thread = None
        tools._camera = mock.Mock()
        tools._camera.is_running.return_value = False
        tools._camera.device.return_value = mock.Mock(index=2, name="DSHOW")
        tools._vision = mock.Mock()
        tools._vision.is_running.return_value = False

        snapshot = tools.health_snapshot()

        self.assertFalse(snapshot["vision_running"])
        self.assertFalse(snapshot["camera_active"])
        self.assertFalse(snapshot["preview_active"])
        self.assertFalse(snapshot["preview_thread_alive"])
        self.assertEqual(snapshot["camera_index"], 2)
        tools._camera.capture_frame.assert_not_called()
        tools._vision.look.assert_not_called()


class SupervisorCircuitTest(unittest.TestCase):
    def test_automatic_restart_stops_at_cap(self) -> None:
        manager = object.__new__(supervisor.ProcessManager)
        manager._stop_event = False
        manager._state = supervisor.SupervisorState(
            restart_streak=supervisor.MAX_RESTART_ATTEMPTS,
            status="error",
            reason="runtime exited with code 1",
        )
        manager.child_process = mock.Mock()
        manager.child_process.poll.return_value = 1
        manager._save_state = mock.Mock()
        start = mock.Mock()

        def stop_after_sleep(_seconds: float) -> None:
            manager._stop_event = True

        with (
            mock.patch.object(manager, "start_runtime", start),
            mock.patch.object(supervisor.time, "sleep", side_effect=stop_after_sleep),
            mock.patch.object(supervisor, "error"),
        ):
            manager._monitor_loop()

        start.assert_not_called()
        self.assertIn("restart cap", manager._state.reason or "")
        self.assertTrue(manager.status()["restart_circuit_open"])

    def test_explicit_start_clears_restart_circuit_state(self) -> None:
        manager = object.__new__(supervisor.ProcessManager)
        manager.child_process = mock.Mock()
        manager.child_process.poll.return_value = None
        manager._stop_event = False
        manager._monitor_thread = None
        manager._state = supervisor.SupervisorState(
            restart_streak=supervisor.MAX_RESTART_ATTEMPTS,
            status="error",
            reason="restart cap reached after 3 consecutive restarts",
        )
        manager._save_state = mock.Mock()

        with (
            mock.patch.object(supervisor.subprocess, "Popen") as popen,
            mock.patch.object(supervisor.threading, "Thread") as thread,
            mock.patch.object(supervisor.time, "time", return_value=1.0),
            mock.patch.object(supervisor, "info"),
        ):
            popen.return_value = mock.Mock(pid=4242)
            thread.return_value = mock.Mock(is_alive=mock.Mock(return_value=True))
            self.assertTrue(manager.start_runtime())

        self.assertEqual(manager._state.restart_streak, 0)
        self.assertIsNone(manager._state.reason)
        self.assertEqual(manager._state.status, "running")
        popen.assert_called_once()
        thread.assert_called_once()

    def test_momentary_health_check_does_not_clear_restart_streak(self) -> None:
        manager = object.__new__(supervisor.ProcessManager)
        manager.child_process = mock.Mock()
        manager.child_process.poll.return_value = None
        manager._save_state = mock.Mock()
        manager._state = supervisor.SupervisorState(
            restart_streak=2,
            status="error",
            reason="runtime exited with code 1",
        )

        with (
            mock.patch.object(supervisor.time, "time", return_value=100.0),
            mock.patch.object(supervisor, "debug"),
        ):
            manager._check_health()

        self.assertEqual(manager._state.restart_streak, 2)
        self.assertEqual(manager._state.reason, "runtime exited with code 1")

    def test_stable_health_clears_restart_streak_after_threshold(self) -> None:
        manager = object.__new__(supervisor.ProcessManager)
        manager.child_process = mock.Mock()
        manager.child_process.poll.return_value = None
        manager._save_state = mock.Mock()
        manager._state = supervisor.SupervisorState(
            restart_streak=2,
            status="error",
            reason="runtime exited with code 1",
        )

        with (
            mock.patch.object(supervisor.time, "time", return_value=100.0),
            mock.patch.object(supervisor, "debug"),
        ):
            manager._check_health()

        self.assertEqual(manager._state.restart_streak, 2)

        with (
            mock.patch.object(supervisor.time, "time", return_value=160.0),
            mock.patch.object(supervisor, "debug"),
            mock.patch.object(supervisor, "info"),
        ):
            manager._check_health()

        self.assertEqual(manager._state.restart_streak, 0)

    def test_runtime_exit_clears_stability_window(self) -> None:
        manager = object.__new__(supervisor.ProcessManager)
        manager._stop_event = False
        manager.child_process = mock.Mock()
        manager.child_process.poll.side_effect = [None, 1]
        manager._save_state = mock.Mock()
        manager._state = supervisor.SupervisorState(
            restart_streak=2,
            status="error",
            reason="runtime exited with code 1",
        )
        manager._state.healthy_since = 100.0
        start = mock.Mock()

        def stop_after_sleep(_seconds: float) -> None:
            manager._stop_event = True

        with (
            mock.patch.object(manager, "start_runtime", start),
            mock.patch.object(supervisor.time, "time", side_effect=[100.0, 110.0]),
            mock.patch.object(supervisor.time, "sleep", side_effect=stop_after_sleep),
            mock.patch.object(supervisor, "debug"),
            mock.patch.object(supervisor, "info"),
            mock.patch.object(supervisor, "error"),
        ):
            manager._monitor_loop()

        snapshot = manager._state.to_dict()
        self.assertIn("healthy_since", snapshot)
        self.assertIsNone(snapshot["healthy_since"])
        self.assertEqual(snapshot["restart_streak"], 3)

    def test_state_persistence_preserves_stability_field_for_old_state(self) -> None:
        fresh = supervisor.SupervisorState().to_dict()
        self.assertIn("healthy_since", fresh)
        self.assertIsNone(fresh["healthy_since"])

        legacy = supervisor.SupervisorState.from_dict(
            {
                "restart_streak": 2,
                "status": "error",
                "reason": "runtime exited with code 1",
            }
        )
        restored = legacy.to_dict()
        self.assertEqual(restored["restart_streak"], 2)
        self.assertEqual(restored["status"], "error")
        self.assertIn("healthy_since", restored)
        self.assertIsNone(restored["healthy_since"])


class CollectorQueueReliabilityTest(unittest.TestCase):
    def test_bridge_drop_counter_increments_when_queue_is_full(self) -> None:
        transport = PhoneTransport(adb_path="adb.exe")
        try:
            capacity = transport.health_snapshot()["max_queued_collector_payloads"]
            for index in range(capacity):
                correlation_id = f"obs_reliability_drop_{index}"
                transport.submit_collector_payload(
                    _collector_payload(correlation_id),
                    expected_correlation_id=correlation_id,
                    expected_display_id=27,
                )

            overflow_id = "obs_reliability_drop_overflow"
            with self.assertRaises(CollectorQueueFull):
                transport.submit_collector_payload(
                    _collector_payload(overflow_id),
                    expected_correlation_id=overflow_id,
                    expected_display_id=27,
                )

            snapshot = transport.health_snapshot()
            self.assertEqual(snapshot["queued_collector_payloads"], capacity)
            self.assertEqual(snapshot["dropped_collector_payloads"], 1)
        finally:
            transport.close()

    def test_closed_transport_rejects_collector_intake(self) -> None:
        transport = PhoneTransport(adb_path="adb.exe")
        transport.close()
        correlation_id = "obs_reliability_closed"

        with self.assertRaises(PhoneDisconnected):
            transport.submit_collector_payload(
                _collector_payload(correlation_id),
                expected_correlation_id=correlation_id,
                expected_display_id=27,
            )

        snapshot = transport.health_snapshot()
        self.assertTrue(snapshot["closed"])
        self.assertEqual(snapshot["queued_collector_payloads"], 0)
        self.assertEqual(snapshot["dropped_collector_payloads"], 0)


class SchedulerHungWorkerTest(unittest.TestCase):
    def test_health_snapshot_does_not_join_a_live_but_hung_worker(self) -> None:
        scheduler = object.__new__(Scheduler)
        scheduler._lock = threading.RLock()
        scheduler._thread = None
        scheduler.last_tick_at = "2026-11-23T00:00:00+00:00"
        scheduler.task_timeout = 30.0
        stuck = mock.Mock()
        stuck.is_alive.return_value = True
        stuck.join.side_effect = AssertionError("health snapshot must not join workers")
        scheduler._alive = {"hung": stuck}

        snapshot = scheduler.health_snapshot()

        self.assertEqual(snapshot["tracked_workers"], 1)
        self.assertEqual(snapshot["live_workers"], 1)
        self.assertEqual(snapshot["stale_worker_records"], 0)
        self.assertEqual(snapshot["task_timeout"], 30.0)
        stuck.join.assert_not_called()


class SupervisorFlappingTest(unittest.TestCase):
    def test_short_healthy_windows_do_not_reset_restart_streak(self) -> None:
        manager = object.__new__(supervisor.ProcessManager)
        manager._stop_event = False
        manager._state = supervisor.SupervisorState(status="running")
        manager.child_process = mock.Mock()
        # Each cycle observes one unexpected exit until the cap opens the circuit.
        manager.child_process.poll.return_value = 1
        manager._save_state = mock.Mock()
        start = mock.Mock()

        def no_sleep(_seconds: float) -> None:
            return None

        with (
            mock.patch.object(manager, "start_runtime", start),
            mock.patch.object(supervisor.time, "sleep", side_effect=no_sleep),
            mock.patch.object(supervisor.time, "time", return_value=100.0),
            mock.patch.object(supervisor, "debug"),
            mock.patch.object(supervisor, "info"),
            mock.patch.object(supervisor, "error"),
        ):
            manager._monitor_loop()

        self.assertEqual(start.call_count, supervisor.MAX_RESTART_ATTEMPTS)
        self.assertTrue(manager.status()["restart_circuit_open"])
        self.assertEqual(
            manager._state.restart_streak,
            supervisor.MAX_RESTART_ATTEMPTS + 1,
        )
        self.assertIsNone(manager._state.healthy_since)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
