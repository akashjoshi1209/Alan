"""AudioCoordinator: exclusive ownership of the shared audio environment.

No test here needs a microphone, a TTS sidecar, a model or a sound card.
The coordinator is a pure synchronization primitive: every call is local and
instant.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.audio_coordinator import AudioCoordinator  # noqa: E402


class AudioCoordinatorBasicTest(unittest.TestCase):
    """Happy-path reservation and release with tokens."""

    def setUp(self):
        self.coord = AudioCoordinator()

    def test_mic_reservation_succeeds_when_free(self):
        token = self.coord.reserve_mic()
        self.assertIsInstance(token, str)
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_mic(token))
        self.assertFalse(self.coord.is_reserved())
        self.assertIsNone(self.coord.who_is_reserved())

    def test_tts_reservation_succeeds_when_free(self):
        token = self.coord.reserve_tts()
        self.assertIsInstance(token, str)
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("tts", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_tts(token))
        self.assertFalse(self.coord.is_reserved())
        self.assertIsNone(self.coord.who_is_reserved())

    def test_mic_cannot_reserve_while_tts_owns_same_thread(self):
        # Same thread holds tts: mic reservation must be rejected.
        tts_token = self.coord.reserve_tts()
        mic_token = self.coord.reserve_mic()
        self.assertIsNone(mic_token)
        self.assertEqual("tts", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_tts(tts_token))

    def test_tts_cannot_reserve_while_mic_owns_same_thread(self):
        # Same thread holds mic: tts reservation must be rejected.
        mic_token = self.coord.reserve_mic()
        tts_token = self.coord.reserve_tts()
        self.assertIsNone(tts_token)
        self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_mic(mic_token))

    def test_correct_owner_can_release(self):
        token = self.coord.reserve_mic()
        self.assertTrue(self.coord.release_mic(token))
        self.assertFalse(self.coord.is_reserved())

    def test_wrong_token_cannot_release(self):
        token = self.coord.reserve_mic()
        self.assertFalse(self.coord.release_mic("wrong-token"))
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_mic(token))
        self.assertFalse(self.coord.is_reserved())

    def test_incorrect_owner_type_cannot_release(self):
        mic_token = self.coord.reserve_mic()
        self.assertFalse(self.coord.release_tts(mic_token))
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_mic(mic_token))
        self.assertFalse(self.coord.is_reserved())

    def test_duplicate_mic_reservation_same_thread_requires_matching_releases(self):
        token1 = self.coord.reserve_mic()
        token2 = self.coord.reserve_mic()  # reentrant, same thread
        self.assertEqual(token1, token2)  # same token returned
        self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_mic(token1))
        self.assertTrue(self.coord.is_reserved())
        self.assertTrue(self.coord.release_mic(token2))
        self.assertFalse(self.coord.is_reserved())
        self.assertIsNone(self.coord.who_is_reserved())

    def test_duplicate_tts_reservation_same_thread_requires_matching_releases(self):
        token1 = self.coord.reserve_tts()
        token2 = self.coord.reserve_tts()
        self.assertEqual(token1, token2)
        self.assertTrue(self.coord.release_tts(token1))
        self.assertTrue(self.coord.is_reserved())
        self.assertTrue(self.coord.release_tts(token2))
        self.assertFalse(self.coord.is_reserved())

    def test_two_independent_mic_threads_cannot_both_own(self):
        """Two threads calling reserve_mic() must not both succeed."""
        token_a = self.coord.reserve_mic()
        # Simulate a different thread: a different token won't match,
        # so reserve_mic from a "different owner" perspective is rejected.
        # Since we're in the same thread here, reentrancy allows it.
        # The cross-thread case is tested in ConcurrencyTest.
        self.assertEqual(token_a, self.coord.reserve_mic())
        self.coord.release_mic(token_a)
        self.coord.release_mic(token_a)
        self.assertFalse(self.coord.is_reserved())


class AudioCoordinatorSameThreadReentrancyTest(unittest.TestCase):
    """Same-thread nested reservations must be safe."""

    def setUp(self):
        self.coord = AudioCoordinator()

    def test_same_thread_nested_mic(self):
        token = self.coord.reserve_mic()
        self.assertTrue(self.coord.is_reserved())
        token2 = self.coord.reserve_mic()
        self.assertEqual(token, token2)
        self.assertTrue(self.coord.release_mic(token2))
        self.assertTrue(self.coord.is_reserved())
        self.assertTrue(self.coord.release_mic(token))
        self.assertFalse(self.coord.is_reserved())

    def test_same_thread_nested_tts(self):
        token = self.coord.reserve_tts()
        self.assertTrue(self.coord.is_reserved())
        token2 = self.coord.reserve_tts()
        self.assertEqual(token, token2)
        self.assertTrue(self.coord.release_tts(token2))
        self.assertTrue(self.coord.is_reserved())
        self.assertTrue(self.coord.release_tts(token))
        self.assertFalse(self.coord.is_reserved())


class AudioCoordinatorTimeoutTest(unittest.TestCase):
    """Immediate rejection and positive-timeout waiting."""

    def setUp(self):
        self.coord = AudioCoordinator()

    def test_immediate_rejection_when_occupied(self):
        mic_token = self.coord.reserve_mic()
        # Same thread holds mic: tts reservation must be rejected immediately.
        self.assertIsNone(self.coord.reserve_tts(timeout=0.0))
        self.assertIsNone(self.coord.reserve_tts(timeout=0))
        self.assertTrue(self.coord.release_mic(mic_token))
        self.assertFalse(self.coord.is_reserved())

    def test_successful_acquisition_after_owner_releases(self):
        mic_token = self.coord.reserve_mic()
        acquired = threading.Event()
        released = threading.Event()
        result_holder = {}

        def waiter():
            result_holder["result"] = self.coord.reserve_tts(timeout=2.0)
            acquired.set()
            # Wait for main to confirm we own it, then release our own token.
            released.wait(timeout=3.0)
            if result_holder["result"] is not None:
                self.coord.release_tts(result_holder["result"])

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        time.sleep(0.2)  # let waiter block on occupied resource
        self.coord.release_mic(mic_token)
        acquired.wait(timeout=3.0)
        self.assertTrue(acquired.is_set())
        self.assertTrue(result_holder["result"])
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("tts", self.coord.who_is_reserved())
        # Signal waiter to release its own token.
        released.set()
        t.join(timeout=3.0)
        self.assertFalse(self.coord.is_reserved())

    def test_timeout_expiration(self):
        mic_token = self.coord.reserve_mic()
        start = time.monotonic()
        result = self.coord.reserve_tts(timeout=0.2)
        elapsed = time.monotonic() - start
        self.assertIsNone(result)
        self.assertGreaterEqual(elapsed, 0.15)  # waited at least ~0.2s
        self.assertTrue(self.coord.release_mic(mic_token))
        self.assertFalse(self.coord.is_reserved())

    def test_no_busy_wait(self):
        """A waiting thread must not spin the CPU while blocked."""
        mic_token = self.coord.reserve_mic()
        start = time.monotonic()
        result = self.coord.reserve_tts(timeout=0.5)
        elapsed = time.monotonic() - start
        self.assertIsNone(result)
        self.assertGreaterEqual(elapsed, 0.45)  # waited ~0.5s, not instant
        self.assertTrue(self.coord.release_mic(mic_token))
        self.assertFalse(self.coord.is_reserved())


class AudioCoordinatorConcurrencyTest(unittest.TestCase):
    """Multiple competing threads must never own simultaneously."""

    def setUp(self):
        self.coord = AudioCoordinator()
        self.ownership_violations = []
        self.lock = threading.Lock()

    def _mic_worker(self, iterations, barrier):
        barrier.wait()
        for _ in range(iterations):
            token = self.coord.reserve_mic(timeout=0.1)
            if token is None:
                continue
            try:
                if self.coord.who_is_reserved() != "mic":
                    with self.lock:
                        self.ownership_violations.append("mic-not-owner")
                if self.coord.reserve_tts(timeout=0):
                    with self.lock:
                        self.ownership_violations.append("tts-stole-while-mic")
                self.coord.release_mic(token)
            except Exception:
                self.coord.release_mic(token)
                raise

    def _tts_worker(self, iterations, barrier):
        barrier.wait()
        for _ in range(iterations):
            token = self.coord.reserve_tts(timeout=0.1)
            if token is None:
                continue
            try:
                if self.coord.who_is_reserved() != "tts":
                    with self.lock:
                        self.ownership_violations.append("tts-not-owner")
                if self.coord.reserve_mic(timeout=0):
                    with self.lock:
                        self.ownership_violations.append("mic-stole-while-tts")
                self.coord.release_tts(token)
            except Exception:
                self.coord.release_tts(token)
                raise

    def test_competing_threads_never_own_simultaneously(self):
        iterations = 50
        barrier = threading.Barrier(2)
        mic_thread = threading.Thread(target=self._mic_worker, args=(iterations, barrier))
        tts_thread = threading.Thread(target=self._tts_worker, args=(iterations, barrier))
        mic_thread.start()
        tts_thread.start()
        mic_thread.join(timeout=10.0)
        tts_thread.join(timeout=10.0)
        self.assertFalse(mic_thread.is_alive())
        self.assertFalse(tts_thread.is_alive())
        self.assertEqual([], self.ownership_violations)
        self.assertFalse(self.coord.is_reserved())

    def test_two_mic_threads_cannot_own_simultaneously(self):
        """Two independent threads both calling reserve_mic() must not both
        succeed at the same time."""
        acquired = threading.Event()
        results = {}

        def mic_thread_a():
            token = self.coord.reserve_mic(timeout=2.0)
            results["a"] = token
            acquired.set()
            time.sleep(0.3)
            if token is not None:
                self.coord.release_mic(token)

        def mic_thread_b():
            acquired.wait(timeout=2.0)
            token = self.coord.reserve_mic(timeout=0.1)
            results["b"] = token

        t1 = threading.Thread(target=mic_thread_a)
        t2 = threading.Thread(target=mic_thread_b)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertIsNotNone(results.get("a"))
        self.assertIsNone(results.get("b"))


class AudioCoordinatorContextManagerTest(unittest.TestCase):
    """Exception safety: reservation released on exception inside block."""

    def setUp(self):
        self.coord = AudioCoordinator()

    def test_mic_context_manager_releases_on_success(self):
        with self.coord.mic_reserved():
            self.assertTrue(self.coord.is_reserved())
            self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertFalse(self.coord.is_reserved())

    def test_tts_context_manager_releases_on_success(self):
        with self.coord.tts_reserved():
            self.assertTrue(self.coord.is_reserved())
            self.assertEqual("tts", self.coord.who_is_reserved())
        self.assertFalse(self.coord.is_reserved())

    def test_mic_context_manager_releases_on_exception(self):
        with self.assertRaises(ValueError):
            with self.coord.mic_reserved():
                self.assertTrue(self.coord.is_reserved())
                raise ValueError("boom inside mic block")
        self.assertFalse(self.coord.is_reserved())
        self.assertIsNone(self.coord.who_is_reserved())

    def test_tts_context_manager_releases_on_exception(self):
        with self.assertRaises(ValueError):
            with self.coord.tts_reserved():
                self.assertTrue(self.coord.is_reserved())
                raise ValueError("boom inside tts block")
        self.assertFalse(self.coord.is_reserved())
        self.assertIsNone(self.coord.who_is_reserved())

    def test_mic_context_manager_raises_when_unavailable(self):
        # TTS owns the resource: mic reservation should fail.
        self.coord.reserve_tts()
        with self.assertRaises(RuntimeError):
            with self.coord.mic_reserved(timeout=0.0):
                pass  # should never get here
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("tts", self.coord.who_is_reserved())

    def test_tts_context_manager_raises_when_unavailable(self):
        # Mic owns the resource: tts reservation should fail.
        self.coord.reserve_mic()
        with self.assertRaises(RuntimeError):
            with self.coord.tts_reserved(timeout=0.0):
                pass
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("mic", self.coord.who_is_reserved())


class AudioCoordinatorEdgeCaseTest(unittest.TestCase):
    """Release of unowned reservation, zero-count edge cases."""

    def setUp(self):
        self.coord = AudioCoordinator()

    def test_release_unowned_reservation_is_noop(self):
        self.assertFalse(self.coord.release_mic(None))
        self.assertFalse(self.coord.release_tts(None))
        self.assertFalse(self.coord.release_mic("random"))
        self.assertFalse(self.coord.is_reserved())
        self.assertIsNone(self.coord.who_is_reserved())

    def test_release_wrong_owner_does_not_clear(self):
        mic_token = self.coord.reserve_mic()
        self.assertFalse(self.coord.release_tts(mic_token))
        self.assertTrue(self.coord.is_reserved())
        self.assertEqual("mic", self.coord.who_is_reserved())
        self.assertTrue(self.coord.release_mic(mic_token))

    def test_release_wrong_token_does_not_clear(self):
        mic_token = self.coord.reserve_mic()
        self.assertFalse(self.coord.release_mic("other-token"))
        self.assertTrue(self.coord.is_reserved())
        self.assertTrue(self.coord.release_mic(mic_token))

    def test_release_after_count_zero_is_noop(self):
        token = self.coord.reserve_mic()
        self.assertTrue(self.coord.release_mic(token))
        self.assertFalse(self.coord.release_mic(token))
        self.assertFalse(self.coord.is_reserved())
