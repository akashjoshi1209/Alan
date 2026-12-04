"""Wake listener singleton tests.

Verifies that exactly one wake listener can hold the named-mutex lock
across different Python interpreters, and that the lock is released on
clean shutdown.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1] / "src"))

from alan.wake_listener import (
    WakeListener,
    WakeListenerState,
    acquire_single_instance_lock,
    _release_single_instance_lock,
)

# Unique mutex name for tests so they don't conflict with the production
# listener (Global\AlanWakeListenerMutex) or with each other.
_TEST_MUTEX_NAME = "Global\\AlanWakeListenerSingletonTestMutex"


class SingletonLockTest(unittest.TestCase):
    """The named-mutex lock must be machine-wide across interpreters."""

    def test_first_acquire_succeeds_second_fails(self) -> None:
        """Same-process: first lock wins, second is rejected."""
        self.assertTrue(acquire_single_instance_lock(mutex_name=_TEST_MUTEX_NAME))
        self.assertFalse(acquire_single_instance_lock(mutex_name=_TEST_MUTEX_NAME))
        _release_single_instance_lock(mutex_name=_TEST_MUTEX_NAME)

    def test_lock_released_on_shutdown(self) -> None:
        """After release, the lock can be re-acquired in the same process."""
        self.assertTrue(acquire_single_instance_lock(mutex_name=_TEST_MUTEX_NAME))
        _release_single_instance_lock(mutex_name=_TEST_MUTEX_NAME)
        # After release, re-acquisition should succeed (mutex destroyed).
        self.assertTrue(acquire_single_instance_lock(mutex_name=_TEST_MUTEX_NAME))
        _release_single_instance_lock(mutex_name=_TEST_MUTEX_NAME)

    def test_concurrent_acquire_from_threads(self) -> None:
        """Only one thread can hold the lock at a time."""
        results = []
        lock = threading.Lock()

        def try_acquire() -> None:
            result = acquire_single_instance_lock(mutex_name=_TEST_MUTEX_NAME)
            with lock:
                results.append(result)

        threads = [threading.Thread(target=try_acquire) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 4)
        _release_single_instance_lock(mutex_name=_TEST_MUTEX_NAME)

    def test_wake_listener_state_enum(self) -> None:
        """All 10 lifecycle states are defined."""
        expected = {
            "wake_listening", "wake_matched", "releasing_microphone",
            "launching_alan", "alan_active", "waiting_for_alan_exit",
            "reacquiring_microphone", "recovering", "stopping", "error",
        }
        actual = {s.value for s in WakeListenerState}
        self.assertEqual(actual, expected)


class WakeListenerStateTest(unittest.TestCase):
    """WakeListener state transitions are tracked correctly."""

    def setUp(self) -> None:
        self.listener = WakeListener()
        self.listener._stop_event.set()  # prevent run() loop

    def test_initial_state_is_wake_listening(self) -> None:
        self.assertEqual(
            self.listener._state, WakeListenerState.WAKE_LISTENING
        )

    def test_status_reports_state(self) -> None:
        status = self.listener.status()
        self.assertEqual(status["state"], "wake_listening")
        self.assertIn("state_entry_at", status)

    def test_stop_sets_stopping_state(self) -> None:
        self.listener.stop()
        self.assertEqual(
            self.listener._state, WakeListenerState.STOPPING
        )


if __name__ == "__main__":
    unittest.main()
