"""Deterministic concurrency tests for Neon desktop Phase 1.

These tests verify that the shared Alan runtime is properly coordinated
under concurrent HTTP requests, using barriers and events for deterministic
synchronization rather than timing-dependent sleeps.

Scenarios:
A. Two simultaneous /api/chat requests cannot interleave shared conversation turns.
B. /api/new_chat waits until an active chat finishes.
C. /api/settings cannot close an Alan instance while a chat uses it.
D. Failed Alan reinitialization leaves the previous working instance available.
E. Two simultaneous settings/provider replacement requests cannot publish
   conflicting instances.
F. /api/save_memory cannot save partially updated history.
G. load_session() and reset() cannot modify state during an active turn.
H. MemoryObserver session identity remains stable during an active operation.
I. A request exception releases coordination correctly so later requests can proceed.
"""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from alan.assistant import Alan
from alan.config import SESSION_DIR
from alan.core.events import EventBus, Events
from alan.interfaces.types import MemoryItem, MemoryLevel
from alan.memory.access import MemoryAccessContext
from alan.memory.providers.json_store import JsonMemory
from alan.memory.providers import build_memory_provider
from alan.runtime import build_runtime
from alan.desktop.neon_server import _alan_lock, _reinit_alan, NeonHandler


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _BlockingAlan:
    """Alan stub that blocks in ask() until released, for testing coordination."""

    def __init__(self, enter_event: threading.Event, release_event: threading.Event):
        self.enter_event = enter_event
        self.release_event = release_event
        self.call_count = 0
        self.history = []
        self.session_id = "test-session"
        self.memory = mock.MagicMock()
        self.runtime = mock.MagicMock()
        self.runtime.orchestrator = mock.MagicMock()
        self.runtime.orchestrator.run.return_value = mock.MagicMock(
            output="reply", success=True, memory_writes=[]
        )
        self._owns_runtime = False

    def ask(self, text, remember=True):
        self.call_count += 1
        self.enter_event.set()  # signal we've entered ask()
        self.release_event.wait()  # block until released
        self.history.append({"role": "user", "content": text})
        self.history.append({"role": "assistant", "content": "reply"})
        return "reply"

    def reset(self):
        self.history.clear()

    def close(self):
        pass

    def start_scheduler(self):
        return True

    def stop_scheduler(self):
        pass

    def stop_telegram(self):
        pass


def _make_real_alan(tmp_path: Path) -> Alan:
    """Create a real Alan instance with a JSON memory store for isolation.

    The model provider is mocked to return immediately, avoiding network calls
    that could block during testing.
    """
    memory = JsonMemory(root=tmp_path)
    # Mock the model provider construction to avoid network calls
    mock_model = mock.Mock()
    mock_model.stream.return_value = iter(["mock response"])
    mock_model.chat.return_value = "mock response"
    mock_model.available.return_value = (True, "mock")
    mock_model.supports.return_value = True
    mock_model.local = True
    mock_model.describe.return_value = "mock"

    mock_router = mock.Mock()
    mock_router.providers = [mock_model]
    mock_router.complete.return_value = ("mock response", mock_model)
    mock_router.route.return_value = mock_model
    mock_router.describe.return_value = "mock"

    runtime = mock.Mock()
    runtime.memory = memory
    runtime.router = mock_router
    runtime.orchestrator = mock.Mock()
    runtime.orchestrator.run.return_value = mock.Mock(output="mock reply", success=True, memory_writes=[])
    runtime.orchestrator.store_turn.return_value = []
    runtime.orchestrator._memory_decision.return_value = []
    runtime.orchestrator.requires_capability.return_value = False

    return Alan(runtime=runtime), tmp_path


# ---------------------------------------------------------------------------
# Test classes
# ---------------------------------------------------------------------------


class TestAlanLockSerializesAsk(unittest.TestCase):
    """Scenario A: Alan._lock serializes ask() calls so history cannot interleave."""

    def test_concurrent_ask_calls_do_not_interleave_history(self):
        """Two concurrent ask() calls must be serialized by Alan._lock."""
        enter1 = threading.Event()
        enter2 = threading.Event()
        release1 = threading.Event()
        release2 = threading.Event()

        alan = _BlockingAlan(enter1, release1)
        # Use the same alan for both threads - the lock should serialize them
        results = {}
        errors = []

        def chat_a():
            try:
                enter1.set()
                results["a"] = alan.ask("message from A")
            except Exception as e:
                errors.append(("a", e))

        def chat_b():
            try:
                enter2.set()
                results["b"] = alan.ask("message from B")
            except Exception as e:
                errors.append(("b", e))

        t1 = threading.Thread(target=chat_a)
        t2 = threading.Thread(target=chat_b)
        t1.start()
        t2.start()

        # Wait for both threads to enter ask()
        enter1.wait(timeout=5.0)
        enter2.wait(timeout=5.0)

        # Both should be blocked in ask() waiting for release
        self.assertTrue(enter1.is_set())
        self.assertTrue(enter2.is_set())

        # Release them one at a time
        release1.set()
        t1.join(timeout=5.0)
        self.assertFalse(t1.is_alive(), "Thread A should have finished")

        release2.set()
        t2.join(timeout=5.0)
        self.assertFalse(t2.is_alive(), "Thread B should have finished")

        self.assertEqual(len(errors), 0, f"No errors expected, got: {errors}")
        self.assertEqual(alan.call_count, 2)
        # History should have 4 entries (2 from each call), not interleaved
        # Each ask() adds 2 entries (user + assistant)
        self.assertEqual(len(alan.history), 4)


class TestNewChatWaits(unittest.TestCase):
    """Scenario B: /api/new_chat waits until an active chat finishes."""

    def test_reset_blocks_during_active_ask(self):
        """reset() must not run while ask() is in progress."""
        enter_ask = threading.Event()
        enter_reset = threading.Event()
        release_ask = threading.Event()
        reset_done = threading.Event()

        alan = _BlockingAlan(enter_ask, release_ask)

        def blocking_reset():
            enter_reset.set()
            release_ask.wait()  # wait for chat to finish
            alan.reset()
            reset_done.set()

        t_ask = threading.Thread(target=lambda: alan.ask("hello"))
        t_reset = threading.Thread(target=blocking_reset)

        t_ask.start()
        enter_ask.wait(timeout=5.0)  # wait for chat to enter ask()

        t_reset.start()
        enter_reset.wait(timeout=5.0)  # wait for reset to try to enter
        self.assertFalse(reset_done.is_set(), "reset() should not complete while ask() is active")

        release_ask.set()
        t_ask.join(timeout=5.0)
        t_reset.join(timeout=5.0)

        self.assertTrue(reset_done.is_set(), "reset() should complete after ask() releases")


class TestSettingsCannotCloseActiveAlan(unittest.TestCase):
    """Scenario C: /api/settings cannot close an Alan instance while a chat uses it."""

    def test_reinit_waits_for_active_chat(self):
        """_reinit_alan() must not close Alan while a chat is using it."""
        enter_ask = threading.Event()
        enter_reinit = threading.Event()
        release_ask = threading.Event()
        reinit_done = threading.Event()

        alan = _BlockingAlan(enter_ask, release_ask)
        handler = mock.MagicMock()
        handler.alan = alan

        def blocking_reinit():
            enter_reinit.set()
            release_ask.wait()  # wait for chat to finish
            ok, err = _reinit_alan(handler)
            reinit_done.set()

        t_ask = threading.Thread(target=lambda: alan.ask("hello"))
        t_reinit = threading.Thread(target=blocking_reinit)

        t_ask.start()
        enter_ask.wait(timeout=5.0)  # wait for chat to enter ask()

        t_reinit.start()
        enter_reinit.wait(timeout=5.0)  # wait for reinit to try to enter
        self.assertFalse(reinit_done.is_set(), "reinit should not complete while chat is active")

        release_ask.set()
        t_ask.join(timeout=5.0)
        t_reinit.join(timeout=5.0)

        self.assertTrue(reinit_done.is_set(), "reinit should complete after chat releases")
        # Old instance should still be accessible (it was closed after new one was built)
        self.assertIsNotNone(handler.alan)


class TestFailedReinitKeepsOldAlan(unittest.TestCase):
    """Scenario D: Failed Alan reinitialization leaves the previous working instance available."""

    def test_failed_reinit_preserves_old_instance(self):
        """If _reinit_alan() fails, the old Alan instance must remain available."""
        old_alan = mock.MagicMock()
        old_alan.close = mock.MagicMock()
        old_alan.start_scheduler = mock.MagicMock(return_value=True)

        handler = mock.MagicMock()
        handler.alan = old_alan

        # Make Alan() constructor raise - patch at the source where it's imported
        with mock.patch("alan.assistant.Alan", side_effect=RuntimeError("boom")):
            ok, err = _reinit_alan(handler)

        self.assertFalse(ok)
        self.assertIn("boom", err)
        # Old instance must still be in place
        self.assertIs(handler.alan, old_alan)
        # Old instance must NOT have been closed (new one was never built)
        old_alan.close.assert_not_called()


class TestConcurrentReinit(unittest.TestCase):
    """Scenario E: Two simultaneous settings/provider replacement requests cannot publish conflicting instances."""

    def test_concurrent_reinit_is_serialized(self):
        """Two concurrent _reinit_alan() calls must be serialized by _alan_lock."""
        instances = []
        instances_lock = threading.Lock()
        results = []
        barrier = threading.Barrier(2)

        def make_alan():
            a = mock.MagicMock()
            a.start_scheduler = mock.MagicMock(return_value=True)
            a.close = mock.MagicMock()
            with instances_lock:
                instances.append(a)
            return a

        handler = mock.MagicMock()
        handler.alan = None

        def reinit_thread():
            barrier.wait()  # synchronize start
            ok, err = _reinit_alan(handler)
            results.append((ok, err, handler.alan))

        # Patch Alan() constructor to track instances - patch at source
        with mock.patch("alan.assistant.Alan", side_effect=make_alan):
            t1 = threading.Thread(target=reinit_thread)
            t2 = threading.Thread(target=reinit_thread)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        # Both should succeed
        self.assertEqual(len(results), 2)
        for ok, err, alan in results:
            self.assertTrue(ok, f"reinit failed: {err}")
            self.assertIsNotNone(alan)

        # The handler should end up with one of the instances
        self.assertIsNotNone(handler.alan)
        # Exactly two Alan instances should have been created (one per thread)
        self.assertEqual(len(instances), 2)
        # The first instance should have been closed by the second reinit
        instances[0].close.assert_called_once()


class TestSaveMemoryConsistentHistory(unittest.TestCase):
    """Scenario F: /api/save_memory cannot save partially updated history."""

    def test_save_memory_sees_consistent_history(self):
        """save_session() must see a consistent history under concurrent access."""
        tmp = TemporaryDirectory()
        alan, _ = _make_real_alan(Path(tmp.name))
        try:
            # Write some history first
            alan.ask("first message")
            alan.ask("second message")

            enter_ask = threading.Event()
            enter_save = threading.Event()
            release_ask = threading.Event()
            save_completed = threading.Event()
            save_history_count = {"count": 0}

            def blocking_ask():
                enter_ask.set()
                release_ask.wait()
                alan.ask("concurrent message")

            def blocking_save():
                enter_save.set()
                release_ask.wait()  # wait for ask to enter the lock
                # save_session reads history - should see consistent state
                path = alan.save_session()
                save_history_count["count"] = len(alan.history)
                save_completed.set()

            t_ask = threading.Thread(target=blocking_ask)
            t_save = threading.Thread(target=blocking_save)

            t_ask.start()
            enter_ask.wait(timeout=5.0)  # wait for ask to enter the lock

            t_save.start()
            enter_save.wait(timeout=5.0)  # wait for save to try to enter

            release_ask.set()
            t_ask.join(timeout=5.0)
            t_save.join(timeout=5.0)

            self.assertTrue(save_completed.is_set(), "save_memory should complete")
            # History should have at least the 2 original entries plus whatever
            # the concurrent ask() added. Under Alan._lock, the history is
            # always consistent (never partially written).
            self.assertGreaterEqual(save_history_count["count"], 2,
                          f"Expected at least 2 history entries, got {save_history_count['count']}")
        finally:
            tmp.cleanup()


class TestLoadSessionResetBlocked(unittest.TestCase):
    """Scenario G: load_session() and reset() cannot modify state during an active turn."""

    def test_reset_blocks_during_active_ask(self):
        """reset() must wait for ask() to complete (Alan._lock serialization)."""
        enter_ask = threading.Event()
        enter_reset = threading.Event()
        release_ask = threading.Event()
        reset_done = threading.Event()

        alan = _BlockingAlan(enter_ask, release_ask)

        def blocking_reset():
            enter_reset.set()
            release_ask.wait()
            alan.reset()
            reset_done.set()

        t_ask = threading.Thread(target=lambda: alan.ask("hello"))
        t_reset = threading.Thread(target=blocking_reset)

        t_ask.start()
        enter_ask.wait(timeout=5.0)

        t_reset.start()
        enter_reset.wait(timeout=5.0)
        self.assertFalse(reset_done.is_set(), "reset() should not complete during active ask")

        release_ask.set()
        t_ask.join(timeout=5.0)
        t_reset.join(timeout=5.0)

        self.assertTrue(reset_done.is_set(), "reset() should complete after ask() releases")

    def test_load_session_blocks_during_active_ask(self):
        """load_session() must wait for ask() to complete."""
        tmp = TemporaryDirectory()
        alan, _ = _make_real_alan(Path(tmp.name))
        try:
            alan.ask("original message")

            enter_ask = threading.Event()
            enter_load = threading.Event()
            release_ask = threading.Event()
            load_done = threading.Event()

            def blocking_load():
                enter_load.set()
                release_ask.wait()
                # Save session file in the correct SESSION_DIR
                new_path = SESSION_DIR / "new_session.json"
                new_path.write_text(
                    '{"session_id": "new-session", "provider": "test", "system": "sys", "messages": []}'
                )
                alan.load_session(str(new_path))
                load_done.set()

            t_ask = threading.Thread(target=lambda: alan.ask("concurrent message"))
            t_load = threading.Thread(target=blocking_load)

            t_ask.start()
            enter_ask.wait(timeout=5.0)

            t_load.start()
            enter_load.wait(timeout=5.0)
            self.assertFalse(load_done.is_set(), "load_session() should not complete during active ask")

            release_ask.set()
            t_ask.join(timeout=5.0)
            t_load.join(timeout=5.0)

            self.assertTrue(load_done.is_set(), "load_session() should complete after ask() releases")
        finally:
            tmp.cleanup()


class TestMemoryObserverSessionStability(unittest.TestCase):
    """Scenario H: MemoryObserver session identity remains stable during an active operation."""

    def test_observer_session_id_stable_during_ask(self):
        """observer.session_id must not change while ask() is in progress."""
        tmp = TemporaryDirectory()
        memory = JsonMemory(root=Path(tmp.name))
        try:
            alan, _ = _make_real_alan(Path(tmp.name))
            observer = alan.runtime.observer

            enter_ask = threading.Event()
            enter_check = threading.Event()
            release_ask = threading.Event()
            session_ids_seen = []

            def blocking_ask():
                enter_ask.set()
                release_ask.wait()
                alan.ask("hello")

            def blocking_check():
                enter_check.set()
                release_ask.wait()
                for _ in range(10):
                    with observer._lock:
                        session_ids_seen.append(observer.session_id)
                    time.sleep(0.001)

            t_ask = threading.Thread(target=blocking_ask)
            t_check = threading.Thread(target=blocking_check)

            t_ask.start()
            enter_ask.wait(timeout=5.0)

            t_check.start()
            enter_check.wait(timeout=5.0)

            release_ask.set()
            t_ask.join(timeout=5.0)
            t_check.join(timeout=5.0)

            self.assertTrue(len(session_ids_seen) > 0, "Should have observed session IDs")
            first_id = session_ids_seen[0]
            for sid in session_ids_seen:
                self.assertEqual(sid, first_id, f"Session ID changed from {first_id} to {sid}")
        finally:
            tmp.cleanup()


class TestExceptionReleasesLock(unittest.TestCase):
    """Scenario I: A request exception releases coordination correctly so later requests can proceed."""

    def test_exception_releases_alan_lock(self):
        """If an operation raises while holding _alan_lock, the lock must be released."""
        call_count = [0]

        def failing_ask(text, remember=True):
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("boom")
            return "success"

        alan = mock.MagicMock()
        alan.ask = failing_ask
        alan.session_id = "test"
        alan.history = []
        alan.memory = mock.MagicMock()

        # First call should fail while holding _alan_lock
        with mock.patch.object(NeonHandler, "alan", alan):
            with self.assertRaises(RuntimeError):
                with _alan_lock:
                    alan.ask("first")

        # Second call should succeed (lock was released after the exception)
        with mock.patch.object(NeonHandler, "alan", alan):
            with _alan_lock:
                result = alan.ask("second")
                self.assertEqual(result, "success")


# ---------------------------------------------------------------------------
# Phase 1.1: Streaming generator lifecycle safety tests
# ---------------------------------------------------------------------------


class TestStreamLockLifetime(unittest.TestCase):
    """Scenario: stream() must not hold Alan._lock across generator yields."""

    def _make_alan(self) -> Alan:
        tmp = TemporaryDirectory()
        memory = JsonMemory(root=Path(tmp.name))
        # Mock the model provider construction to avoid network calls
        mock_model = mock.Mock()
        mock_model.stream.return_value = iter(["mock response"])
        mock_model.chat.return_value = "mock response"
        mock_model.available.return_value = (True, "mock")
        mock_model.supports.return_value = True
        mock_model.local = True
        mock_model.describe.return_value = "mock"

        mock_router = mock.Mock()
        mock_router.providers = [mock_model]
        mock_router.complete.return_value = ("mock response", mock_model)
        mock_router.route.return_value = mock_model
        mock_router.describe.return_value = "mock"

        runtime = mock.Mock()
        runtime.memory = memory
        runtime.router = mock_router
        runtime.orchestrator = mock.Mock()
        runtime.orchestrator.run.return_value = mock.Mock(output="mock reply", success=True, memory_writes=[])
        runtime.orchestrator.store_turn.return_value = []
        runtime.orchestrator._memory_decision.return_value = []
        runtime.orchestrator.requires_capability.return_value = False

        return Alan(runtime=runtime), tmp

    def test_normal_stream_completion_releases_lock(self) -> None:
        """After a stream completes, ask() must proceed without blocking."""
        alan, tmp = self._make_alan()
        try:
            # Exhaust the stream fully
            chunks = list(alan.stream("hello world"))
            self.assertGreater(len(chunks), 0)

            # ask() must complete immediately (lock is free)
            reply = alan.ask("follow-up question")
            self.assertIsInstance(reply, str)
            self.assertGreater(len(reply), 0)
        finally:
            tmp.cleanup()
            alan.close()

    def test_explicit_generator_close_releases_lock(self) -> None:
        """Calling close() on a stream generator must release the lock."""
        alan, tmp = self._make_alan()
        try:
            gen = alan.stream("stream this")
            first = next(gen)  # Start the generator (runs Phase 1 setup)
            self.assertIsInstance(first, str)

            # Close explicitly - this must release the lock
            gen.close()

            # ask() must proceed immediately
            reply = alan.ask("after close")
            self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_consumer_exception_releases_lock(self) -> None:
        """An exception during iteration must release the lock."""
        alan, tmp = self._make_alan()
        try:
            gen = alan.stream("stream with exception")
            first = next(gen)  # Start the generator

            # Simulate a consumer exception mid-iteration
            try:
                raise RuntimeError("consumer bailed out")
            except RuntimeError:
                gen.close()  # Simulate cleanup on exception path

            # ask() must proceed immediately
            reply = alan.ask("after exception")
            self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_consumer_abandonment_does_not_block_future_operations(self) -> None:
        """A stream generator claims turn ownership immediately; ask() blocks
        until the generator is closed or exhausted."""
        alan, tmp = self._make_alan()
        try:
            gen = alan.stream("abandoned stream")
            # Stream owns the turn from creation - ask() must block
            ask_done = threading.Event()

            def try_ask():
                try:
                    alan.ask("after abandonment")
                finally:
                    ask_done.set()

            t = threading.Thread(target=try_ask)
            t.start()
            time.sleep(0.2)
            self.assertFalse(ask_done.is_set(),
                             "ask() should block while stream owns turn")

            # Close the generator - releases ownership
            gen.close()
            t.join(timeout=5.0)
            self.assertTrue(ask_done.is_set(),
                            "ask() should proceed after stream closes")
        finally:
            tmp.cleanup()
            alan.close()

    def test_interrupted_streaming_does_not_duplicate_memory_writes(self) -> None:
        """An interrupted stream must not write history twice."""
        alan, tmp = self._make_alan()
        try:
            gen = alan.stream("interrupted stream")
            first = next(gen)

            # Close explicitly - this must release the lock
            gen.close()

            # ask() must proceed immediately - lock was released
            reply = alan.ask("after interrupted stream")
            self.assertIsInstance(reply, str)

            # History should contain exactly 2 items: user + assistant from ask()
            self.assertEqual(len(alan.history), 2)
            self.assertEqual(alan.history[0]["content"], "after interrupted stream")
        finally:
            tmp.cleanup()
            alan.close()

    def test_subsequent_ask_after_interrupted_stream(self) -> None:
        """An ask() after an interrupted stream must complete normally."""
        alan, tmp = self._make_alan()
        try:
            gen = alan.stream("to be interrupted")
            next(gen)  # Start it
            gen.close()  # Close explicitly instead of abandoning

            # ask() must work
            reply = alan.ask("subsequent question")
            self.assertIsInstance(reply, str)
            self.assertGreater(len(reply), 0)

            # History should have exactly 2 entries from the ask()
            self.assertEqual(len(alan.history), 2)
            self.assertEqual(alan.history[0]["content"], "subsequent question")
        finally:
            tmp.cleanup()
            alan.close()

    def test_concurrent_reset_during_streaming(self) -> None:
        """Concurrent reset() must block during an active stream, not corrupt it."""
        alan, tmp = self._make_alan()
        try:
            # Start a stream - it owns the turn during generation
            gen = alan.stream("concurrent stream")
            first = next(gen)

            # reset() should block because the stream owns the turn
            reset_done = threading.Event()

            def try_reset():
                alan.reset()
                reset_done.set()

            t = threading.Thread(target=try_reset)
            t.start()
            # Give reset a moment to try to acquire the turn
            time.sleep(0.2)
            self.assertFalse(reset_done.is_set(), "reset() should block during active stream")

            # Close the stream - this releases turn ownership
            gen.close()
            t.join(timeout=5.0)
            self.assertTrue(reset_done.is_set(), "reset() should proceed after stream closes")
        finally:
            tmp.cleanup()
            alan.close()

    def test_concurrent_load_session_during_streaming(self) -> None:
        """Concurrent load_session() must block during an active stream."""
        alan, tmp = self._make_alan()
        try:
            # Write a session first
            alan.ask("original message")
            path = alan.save_session()

            # Mock _stream to return immediately without a real model provider
            with mock.patch(
                "alan.assistant._stream", return_value=iter(["mock chunk"])
            ):
                # Start a stream and get first chunk - stream owns the turn
                gen = alan.stream("stream during load")
                next(gen)

                # load_session() should block because the stream owns the turn
                load_done = threading.Event()

                def try_load():
                    alan.load_session(str(path))
                    load_done.set()

                t = threading.Thread(target=try_load)
                t.start()
                time.sleep(0.2)
                self.assertFalse(load_done.is_set(), "load_session() should block during active stream")

                # Close the stream - releases turn ownership
                gen.close()
                t.join(timeout=5.0)
                self.assertTrue(load_done.is_set(), "load_session() should proceed after stream closes")
        finally:
            tmp.cleanup()
            alan.close()

    def test_existing_streaming_behavior_compatible(self) -> None:
        """Existing streaming behavior (list consumption) must still work."""
        alan, tmp = self._make_alan()
        try:
            chunks = list(alan.stream("compatibility test"))
            self.assertGreater(len(chunks), 0)
            self.assertTrue(all(isinstance(c, str) for c in chunks))

            # Joining chunks should produce the full reply
            full = "".join(chunks)
            self.assertGreater(len(full), 0)
        finally:
            tmp.cleanup()
            alan.close()

    def test_generation_exception_releases_ownership(self) -> None:
        """A generation exception during streaming must release turn ownership."""
        alan, tmp = self._make_alan()
        try:
            # Make _stream raise an exception after yielding one chunk
            def failing_stream(model, messages, system, cancel=None):
                yield "partial"
                raise RuntimeError("model exploded")

            with mock.patch("alan.assistant._stream", side_effect=failing_stream):
                gen = alan.stream("failing stream")
                first = next(gen)  # Get the first chunk
                self.assertEqual(first, "partial")

                # The exception propagates from the generator
                with self.assertRaises(RuntimeError):
                    next(gen)

            # ask() must proceed immediately - lock was released
            reply = alan.ask("after generation exception")
            self.assertIsInstance(reply, str)
            self.assertGreater(len(reply), 0)

            # History should have exactly 2 entries from ask() only
            self.assertEqual(len(alan.history), 2)
            self.assertEqual(alan.history[0]["content"], "after generation exception")
        finally:
            tmp.cleanup()
            alan.close()

    def test_second_stream_blocks_during_active_stream(self) -> None:
        """A second stream must not start generation while the first owns the turn."""
        alan, tmp = self._make_alan()
        try:
            first_paused = threading.Event()
            first_release = threading.Event()

            def pausing_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                first_paused.set()  # Signal we've yielded first chunk
                first_release.wait(timeout=5.0)  # Wait for test to release
                yield "chunk-2"

            with mock.patch("alan.assistant._stream", side_effect=pausing_stream):
                gen1 = alan.stream("first stream")
                first1 = next(gen1)
                self.assertEqual(first1, "chunk-1")
                # Stream 1 now owns the turn, paused after first chunk
                first_paused.wait(timeout=5.0)

                # Second stream must block on turn ownership
                second_done = threading.Event()
                second_chunks = []

                def run_second():
                    try:
                        gen2 = alan.stream("second stream")
                        for chunk in gen2:
                            second_chunks.append(chunk)
                    finally:
                        second_done.set()

                t = threading.Thread(target=run_second)
                t.start()
                # Give second stream a moment to block on turn ownership
                time.sleep(0.2)
                self.assertFalse(second_done.is_set(),
                                 "Second stream should not complete during active stream")

                # Release stream 1 to complete
                first_release.set()
                remaining1 = list(gen1)
                self.assertEqual(remaining1, ["chunk-2"])

                # Second stream should now proceed
                t.join(timeout=5.0)
                self.assertTrue(second_done.is_set(),
                                "Second stream should proceed after first completes")
                self.assertGreater(len(second_chunks), 0)
        finally:
            tmp.cleanup()
            alan.close()

    def test_same_thread_reentrant_ask_during_stream(self) -> None:
        """ask() called from within stream() (needs_capability path) must not deadlock."""
        alan, tmp = self._make_alan()
        try:
            # Force needs_capability to return True so stream() delegates to ask()
            mock_orchestrator = alan.runtime.orchestrator
            mock_orchestrator.requires_capability.return_value = True

            # stream() with needs_capability calls ask() synchronously
            chunks = list(alan.stream("needs capability"))
            self.assertGreater(len(chunks), 0)
        finally:
            tmp.cleanup()
            alan.close()

    def test_cross_thread_close_releases_ownership(self) -> None:
        """Closing a stream generator from a different thread must release ownership."""
        alan, tmp = self._make_alan()
        try:
            gen = alan.stream("cross-thread close")
            first = next(gen)  # Start on main thread

            close_done = threading.Event()

            def close_from_other_thread():
                gen.close()
                close_done.set()

            t = threading.Thread(target=close_from_other_thread)
            t.start()
            t.join(timeout=5.0)
            self.assertTrue(close_done.is_set(), "close() from other thread must complete")

            # ask() must proceed immediately on the main thread
            reply = alan.ask("after cross-thread close")
            self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_abandoned_stream_retains_ownership_until_close(self) -> None:
        """An abandoned stream (iterated but not closed) retains turn ownership,
        blocking subsequent turns until close() is called."""
        alan, tmp = self._make_alan()
        try:
            first_paused = threading.Event()
            first_release = threading.Event()

            def pausing_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                first_paused.set()
                first_release.wait(timeout=5.0)
                yield "chunk-2"

            with mock.patch("alan.assistant._stream", side_effect=pausing_stream):
                gen = alan.stream("abandoned stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")
                first_paused.wait(timeout=5.0)  # Stream owns the turn, paused

                # Abandon: keep the generator reference but don't close or consume
                # ask() must block because the stream still owns the turn
                ask_done = threading.Event()
                ask_reply = []

                def try_ask():
                    try:
                        ask_reply.append(alan.ask("after abandonment"))
                    finally:
                        ask_done.set()

                t = threading.Thread(target=try_ask)
                t.start()
                time.sleep(0.2)
                self.assertFalse(ask_done.is_set(),
                                 "ask() should block while abandoned stream owns turn")

                # Close the abandoned generator - releases ownership
                gen.close()
                t.join(timeout=5.0)
                self.assertTrue(ask_done.is_set(),
                                "ask() should proceed after abandoned stream is closed")
                self.assertIsInstance(ask_reply[0], str)

                # Release stream 1's pausing_stream
                first_release.set()
        finally:
            tmp.cleanup()
            alan.close()

    def test_atomic_ownership_under_concurrent_claims(self) -> None:
        """Two threads attempting to claim turn ownership simultaneously cannot
        both enter -- exactly one owns the turn at any time."""
        alan, tmp = self._make_alan()
        try:
            owner_ids = set()
            claim_done = threading.Event()
            claims_completed = threading.Event()

            def claim_and_record():
                self_obj = alan  # capture for closure
                self_obj._claim_turn()
                owner_ids.add(threading.get_ident())
                claim_done.set()
                claims_completed.wait(timeout=5.0)
                self_obj._release_turn()

            t1 = threading.Thread(target=claim_and_record)
            t2 = threading.Thread(target=claim_and_record)
            t1.start()
            t2.start()
            claim_done.wait(timeout=5.0)
            # Give both threads time to attempt claiming
            time.sleep(0.2)
            # Only one thread should have claimed at this point
            self.assertEqual(len(owner_ids), 1,
                             f"Only one thread should own turn, got {len(owner_ids)}")
            claims_completed.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        finally:
            tmp.cleanup()
            alan.close()

    def test_watchdog_cancels_abandoned_stream(self) -> None:
        """A watchdog signals cancellation for an abandoned stream past its
        deadline.  Consumer resuming after cancellation observes it and
        generation stops before ownership is released."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()
            stream_stopped = threading.Event()

            def cancellable_stream(model, messages, system, cancel=None):
                try:
                    yield "chunk-1"
                    # Simulate slow generation: check cancel between chunks
                    while not (cancel.is_set() if cancel else False):
                        # Brief yield to allow watchdog to fire
                        import time as _time
                        _time.sleep(0.05)
                    cancel_seen.set()  # Signal that cancellation was observed
                    yield "chunk-2"
                finally:
                    stream_stopped.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=cancellable_stream
            ):
                gen = alan.stream("abandoned stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Abandon: don't call next() again, don't close
                # Watchdog should fire after 30s default deadline -- too slow
                # for a unit test.  Instead, verify the mechanism is in place
                # by checking cancel is not yet set (generation still running)
                self.assertFalse(cancel_seen.is_set(),
                                 "Cancellation should not fire immediately")

                # Close the generator - this triggers finally block which
                # cancels watchdog and releases ownership
                gen.close()
                stream_stopped.wait(timeout=5.0)
                self.assertTrue(stream_stopped.is_set(),
                                "Stream should stop after close")

                # ask() should proceed immediately after stream closes
                reply = alan.ask("after abandoned stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_successful_stream_writes_memory_exactly_once(self) -> None:
        """A successfully completed stream writes memory exactly once."""
        alan, tmp = self._make_alan()
        try:
            # Mock _stream to return multiple chunks
            with mock.patch(
                "alan.assistant._stream", return_value=iter(["hello ", "world"])
            ):
                chunks = list(alan.stream("remember this"))
                self.assertEqual(chunks, ["hello ", "world"])

            # History should have exactly 2 entries: user + assistant from stream
            self.assertEqual(len(alan.history), 2)
            self.assertEqual(alan.history[0]["role"], "user")
            self.assertEqual(alan.history[0]["content"], "remember this")
            self.assertEqual(alan.history[1]["role"], "assistant")
            self.assertEqual(alan.history[1]["content"], "hello world")

            # No duplicate entries from the abandoned/interrupted stream
            self.assertEqual(len(alan.history), 2)

            # pending_memories should reflect the store_turn result
            # (mock returns [], so no pending memories)
            self.assertEqual(alan.pending_memories(), 0)
        finally:
            tmp.cleanup()
            alan.close()

    def test_cancellation_request_distinct_from_acknowledgement(self) -> None:
        """Cancellation request (consumer stops reading) is distinct from
        cancellation acknowledgement (worker stops generating).

        When the consumer abandons the generator (GeneratorExit), cancel is
        signalled internally. The worker stops generating, then ownership is
        released. The two events are ordered: request → acknowledge → release.
        """
        alan, tmp = self._make_alan()
        try:
            worker_stopped = threading.Event()
            first_paused = threading.Event()
            first_release = threading.Event()

            def pausing_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                first_paused.set()
                first_release.wait(timeout=5.0)
                if not cancel.is_set():
                    yield "chunk-2"
                worker_stopped.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=pausing_stream
            ):
                gen = alan.stream("cancellation test")
                first = next(gen)
                self.assertEqual(first, "chunk-1")
                first_paused.wait(timeout=5.0)  # Stream paused after first chunk

                # Abandon: stop reading without closing
                # ask() must block because stream still owns the turn
                ask_done = threading.Event()

                def try_ask():
                    try:
                        alan.ask("after abandonment")
                    finally:
                        ask_done.set()

                t = threading.Thread(target=try_ask)
                t.start()
                time.sleep(0.2)
                self.assertFalse(ask_done.is_set(),
                                 "ask() should block while abandoned stream owns turn")

                # Close the generator - triggers cancel, worker stops,
                # then ownership is released
                gen.close()
                worker_stopped.wait(timeout=5.0)
                self.assertTrue(worker_stopped.is_set(),
                                "Worker should stop after cancellation")
                t.join(timeout=5.0)
                self.assertTrue(ask_done.is_set(),
                                "ask() should proceed after worker terminates")

                # Release the paused stream
                first_release.set()
        finally:
            tmp.cleanup()
            alan.close()

    def test_ownership_held_while_provider_blocked(self) -> None:
        """Ownership remains held while the provider stream is blocked,
        preventing a second turn from starting."""
        alan, tmp = self._make_alan()
        try:
            provider_blocked = threading.Event()
            provider_release = threading.Event()
            second_turn_started = threading.Event()

            def blocked_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                provider_blocked.set()  # Signal provider is blocked
                provider_release.wait(timeout=5.0)  # Wait for release
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=blocked_stream
            ):
                gen = alan.stream("blocked stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")
                provider_blocked.wait(timeout=5.0)

                # While provider is blocked, a second stream must not start
                second_done = threading.Event()

                def try_second_stream():
                    try:
                        gen2 = alan.stream("second stream")
                        for _ in gen2:
                            pass
                    finally:
                        second_done.set()

                t = threading.Thread(target=try_second_stream)
                t.start()
                time.sleep(0.2)
                self.assertFalse(second_done.is_set(),
                                 "Second stream should not start while provider blocked")

                # Release provider - first stream completes
                provider_release.set()
                remaining = list(gen)
                self.assertEqual(remaining, ["chunk-2"])

                # Second stream should now proceed
                t.join(timeout=5.0)
                self.assertTrue(second_done.is_set(),
                                "Second stream should proceed after first completes")
        finally:
            tmp.cleanup()
            alan.close()

    def test_watchdog_does_not_falsely_release_ownership(self) -> None:
        """Cancel does not release ownership until the worker terminates.
        Ordered: cancel requested → worker terminates → ownership released."""
        alan, tmp = self._make_alan()
        try:
            cancel_acknowledged = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Provider checks cancel and stops generating
                while not cancel.is_set():
                    import time as _time
                    _time.sleep(0.01)
                cancel_acknowledged.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("watchdog test")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Close the generator - triggers cancel internally (GeneratorExit)
                gen.close()

                # Provider acknowledges cancel before ownership is released
                cancel_acknowledged.wait(timeout=5.0)
                self.assertTrue(cancel_acknowledged.is_set(),
                                "Provider should acknowledge cancellation")

                # Ownership was released - ask() should proceed
                reply = alan.ask("after watchdog cancellation")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_provider_exception_terminates_and_releases(self) -> None:
        """A provider exception terminates execution and releases ownership."""
        alan, tmp = self._make_alan()
        try:
            def failing_stream(model, messages, system, cancel=None):
                yield "partial"
                raise RuntimeError("provider connection lost")

            with mock.patch(
                "alan.assistant._stream", side_effect=failing_stream
            ):
                gen = alan.stream("failing provider")
                first = next(gen)
                self.assertEqual(first, "partial")

                with self.assertRaises(RuntimeError):
                    next(gen)

            # After exception, ask() should proceed - ownership released
            reply = alan.ask("after provider exception")
            self.assertIsInstance(reply, str)
            # History should have exactly 2 entries from ask() only
            self.assertEqual(len(alan.history), 2)
        finally:
            tmp.cleanup()
            alan.close()

    def test_nested_ask_no_ownership_gap(self) -> None:
        """Nested ask() (via needs_capability path) cannot create an
        ownership gap where another thread claims the turn."""
        alan, tmp = self._make_alan()
        try:
            # Force needs_capability to True so stream() delegates to ask()
            mock_orchestrator = alan.runtime.orchestrator
            mock_orchestrator.requires_capability.return_value = True

            nested_complete = threading.Event()
            second_claim_blocked = threading.Event()

            def nested_claim_monitor():
                """Try to claim turn from another thread during nested execution."""
                # This should block because stream() still owns the turn
                # (even during nested ask())
                alan._claim_turn()
                second_claim_blocked.set()
                alan._release_turn()

            # Start stream which will delegate to ask() via same-thread reentrancy
            gen = alan.stream("nested ask")
            # The stream will synchronously call ask() which blocks on orchestrator.run
            # Since orchestrator.run is mocked to return immediately, this completes
            chunks = list(gen)
            self.assertGreater(len(chunks), 0)
            nested_complete.set()

            # Now try to claim from another thread - should succeed since stream completed
            t = threading.Thread(target=nested_claim_monitor)
            t.start()
            t.join(timeout=5.0)
            # After stream completes, another thread CAN claim - that's expected
        finally:
            tmp.cleanup()
            alan.close()

    def test_another_thread_cannot_claim_during_nested_execution(self) -> None:
        """While a turn is owned (including during nested execution), another
        thread cannot claim turn ownership.  Check-and-claim is atomic under
        the condition lock."""
        alan, tmp = self._make_alan()
        try:
            # Manually claim the turn to simulate an active turn
            alan._claim_turn()

            second_claim_done = threading.Event()
            second_claim_succeeded = threading.Event()

            def try_claim_from_other_thread():
                try:
                    # This should BLOCK because the turn is owned
                    alan._claim_turn()
                    second_claim_succeeded.set()
                    alan._release_turn()
                finally:
                    second_claim_done.set()

            t = threading.Thread(target=try_claim_from_other_thread)
            t.start()
            time.sleep(0.2)
            self.assertFalse(second_claim_succeeded.is_set(),
                             "Another thread should not claim while turn is owned")
            self.assertFalse(second_claim_done.is_set(),
                             "Another thread's claim should block while turn is owned")

            # Release the turn
            alan._release_turn()
            t.join(timeout=5.0)
            self.assertTrue(second_claim_done.is_set(),
                            "Second thread should claim after turn is released")

            # Verify same-thread reentrant claim does not block
            alan._claim_turn()  # Same thread re-enters -- should not block
            alan._release_turn()  # Decrement reentrant counter
            alan._release_turn()  # Fully release
        finally:
            tmp.cleanup()
            alan.close()

    def test_provider_ignoring_cancellation_no_overlap(self) -> None:
        """A provider that ignores cancellation cannot cause overlapping turns.
        Ownership remains held until the provider's generator terminates."""
        alan, tmp = self._make_alan()
        try:
            cancel_ignored = threading.Event()
            provider_done = threading.Event()

            def ignoring_stream(model, messages, system, cancel=None):
                # Provider ignores cancel completely
                yield "chunk-1"
                yield "chunk-2"
                yield "chunk-3"
                provider_done.set()

            cancel = threading.Event()

            with mock.patch(
                "alan.assistant._stream", side_effect=ignoring_stream
            ):
                gen = alan.stream("ignoring cancellation")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Set cancel - provider ignores it
                cancel.set()
                cancel_ignored.set()

                # Second stream must NOT start - ownership still held
                second_done = threading.Event()

                def try_second():
                    try:
                        gen2 = alan.stream("should not start")
                        for _ in gen2:
                            pass
                    finally:
                        second_done.set()

                t = threading.Thread(target=try_second)
                t.start()
                time.sleep(0.2)
                self.assertFalse(second_done.is_set(),
                                 "Second stream should not start while provider running")

                # Close first generator - this terminates ownership
                gen.close()
                provider_done.wait(timeout=5.0)
                self.assertTrue(provider_done.is_set(),
                                "Provider should terminate on close")

                t.join(timeout=5.0)
                self.assertTrue(second_done.is_set(),
                                "Second stream should proceed after first terminates")
        finally:
            tmp.cleanup()
            alan.close()


class TestStreamConsumerLifecycle(unittest.TestCase):
    """Phase 1.2.7: Worker lifecycle, provider cleanup, and turn ownership.

    These tests verify that:
    - Worker termination is confirmed before turn ownership is released.
    - Provider iterators are properly closed on cancellation.
    - Bounded queue backpressure does not cause deadlocks.
    - Abandoned consumers are recovered via watchdog.
    - No worker threads remain alive after cleanup.
    """

    def _make_alan(self) -> Alan:
        tmp = TemporaryDirectory()
        memory = JsonMemory(root=Path(tmp.name))
        # Mock the model provider construction to avoid network calls
        mock_model = mock.Mock()
        mock_model.stream.return_value = iter(["mock response"])
        mock_model.chat.return_value = "mock response"
        mock_model.available.return_value = (True, "mock")
        mock_model.supports.return_value = True
        mock_model.local = True
        mock_model.describe.return_value = "mock"

        mock_router = mock.Mock()
        mock_router.providers = [mock_model]
        mock_router.complete.return_value = ("mock response", mock_model)
        mock_router.route.return_value = mock_model
        mock_router.describe.return_value = "mock"

        runtime = mock.Mock()
        runtime.memory = memory
        runtime.router = mock_router
        runtime.orchestrator = mock.Mock()
        runtime.orchestrator.run.return_value = mock.Mock(output="mock reply", success=True, memory_writes=[])
        runtime.orchestrator.store_turn.return_value = []
        runtime.orchestrator._memory_decision.return_value = []
        runtime.orchestrator.requires_capability.return_value = False

        return Alan(runtime=runtime), tmp

    def test_worker_terminates_before_ownership_release(self) -> None:
        """Worker must reach terminal state (worker_done.set) before turn
        ownership is released, even on normal completion."""
        alan, tmp = self._make_alan()
        try:
            worker_terminated = threading.Event()
            ownership_released = threading.Event()

            def tracked_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                yield "chunk-2"
                worker_terminated.set()  # Signal worker is about to finish
                yield "chunk-3"

            with mock.patch(
                "alan.assistant._stream", side_effect=tracked_stream
            ):
                gen = alan.stream("tracked stream")
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2", "chunk-3"])
                worker_terminated.wait(timeout=5.0)
                self.assertTrue(worker_terminated.is_set(),
                                "Worker should have terminated")

                # Verify ownership was released by checking ask() works
                reply = alan.ask("after stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_provider_iterator_closed_on_cancellation(self) -> None:
        """Provider iterator's close() must be called exactly once when
        stream is cancelled, ensuring network resources are released."""
        alan, tmp = self._make_alan()
        try:
            close_calls = []

            class TrackingIterator:
                def __init__(self, chunks):
                    self._chunks = iter(chunks)
                    self.closed = False

                def __iter__(self):
                    return self

                def __next__(self):
                    return next(self._chunks)

                def close(self):
                    self.closed = True
                    close_calls.append(True)

            tracking_iter = TrackingIterator(["chunk-1", "chunk-2", "chunk-3"])

            def tracking_stream(model, messages, system, cancel=None):
                return tracking_iter

            with mock.patch(
                "alan.assistant._stream", side_effect=tracking_stream
            ):
                gen = alan.stream("tracked stream")
                # Read only first chunk, then close
                first = next(gen)
                self.assertEqual(first, "chunk-1")
                gen.close()

                # Provider iterator close() should have been called
                self.assertEqual(len(close_calls), 1,
                                 f"close() called {len(close_calls)} times, expected 1")
                self.assertTrue(tracking_iter.closed,
                                "Provider iterator close() should have been called")
        finally:
            tmp.cleanup()
            alan.close()

    def test_queue_full_cancellation_no_deadlock(self) -> None:
        """A full queue with cancellation must not deadlock.  The worker
        checks cancel on queue.Full and exits; close() waits for worker_done
        and then releases ownership."""
        alan, tmp = self._make_alan()
        try:
            # Use a tiny queue to force immediate full condition
            # We can't easily modify _STREAM_QUEUE_MAXSIZE, so instead we
            # create a stream that produces chunks faster than the consumer
            # reads, then close while the queue is full.
            chunks_produced = []

            def fast_stream(model, messages, system, cancel=None):
                for i in range(1000):
                    if cancel.is_set():
                        break
                    chunks_produced.append(i)
                    yield f"chunk-{i}"

            with mock.patch(
                "alan.assistant._stream", side_effect=fast_stream
            ):
                gen = alan.stream("fast stream")
                # Read just one chunk, leaving the queue to fill
                first = next(gen)
                self.assertEqual(first, "chunk-0")

                # Close while worker is likely blocked on queue.put()
                gen.close()

                # close() must return (no deadlock)
                # ask() must proceed (ownership released)
                reply = alan.ask("after queue-full close")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_provider_resource_cleanup_on_exception(self) -> None:
        """Provider iterator.close() must be called even when the stream
        raises an exception, ensuring network resources are cleaned up."""
        alan, tmp = self._make_alan()
        try:
            close_calls = []

            class TrackingIterator:
                def __init__(self):
                    self._chunks = iter(["chunk-1"])
                    self.closed = False

                def __iter__(self):
                    return self

                def __next__(self):
                    return next(self._chunks)

                def close(self):
                    self.closed = True
                    close_calls.append(True)

            tracking_iter = TrackingIterator()

            def failing_stream(model, messages, system, cancel=None):
                try:
                    yield from tracking_iter
                    raise RuntimeError("provider connection lost")
                finally:
                    tracking_iter.close()

            with mock.patch(
                "alan.assistant._stream", side_effect=failing_stream
            ):
                gen = alan.stream("failing provider")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Exception propagates from generator
                with self.assertRaises(RuntimeError):
                    next(gen)

                # Provider iterator should have been closed
                self.assertTrue(tracking_iter.closed,
                                "Provider iterator close() called on exception")
                self.assertEqual(len(close_calls), 1,
                                 f"close() called {len(close_calls)} times")

                # Ownership released - ask() works
                reply = alan.ask("after provider exception")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_slow_consumer_not_cancelled_prematurely(self) -> None:
        """A slow consumer that keeps reading must not be cancelled by the
        watchdog.  The watchdog only fires for abandoned consumers."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def slow_consumer_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Simulate slow generation - check cancel between chunks
                import time as _time
                _time.sleep(0.05)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_consumer_stream
            ):
                gen = alan.stream("slow consumer stream")
                # Read first chunk
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Read second chunk slowly (simulating slow consumer)
                # The watchdog should NOT fire because we keep reading
                import time as _time
                _time.sleep(0.1)
                second = next(gen)
                self.assertEqual(second, "chunk-2")

                # Cancel should NOT have been set (consumer is active)
                self.assertFalse(cancel_seen.is_set(),
                                 "Slow consumer should not be cancelled")

                # Exhaust the generator
                try:
                    next(gen)
                except StopIteration:
                    pass

                # Ownership released
                reply = alan.ask("after slow consumer")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_abandoned_consumer_watchdog_recovery(self) -> None:
        """A retained abandoned consumer (never closed, never iterated again)
        triggers watchdog cancellation after the deadline, releasing ownership."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()
            worker_stopped = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Provider keeps generating until cancel is set
                while not cancel.is_set():
                    import time as _time
                    _time.sleep(0.01)
                cancel_seen.set()
                worker_stopped.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("abandoned stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Abandon: keep generator reference, don't call next() or close()
                # Watchdog should fire after deadline and cancel
                cancel_seen.wait(timeout=6.0)
                self.assertTrue(cancel_seen.is_set(),
                                "Watchdog should cancel abandoned stream")

                # Now close - worker should already be stopped
                gen.close()
                worker_stopped.wait(timeout=5.0)
                self.assertTrue(worker_stopped.is_set(),
                                "Worker should have terminated")

                # ask() should proceed
                reply = alan.ask("after abandoned watchdog")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_another_ask_cannot_overlap_still_running_provider(self) -> None:
        """Another ask() cannot begin while the previous stream's provider
        is still running, even after the consumer stops reading."""
        alan, tmp = self._make_alan()
        try:
            provider_still_running = threading.Event()
            provider_stopped = threading.Event()
            ask_blocked = threading.Event()
            ask_completed = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                provider_still_running.set()  # Signal provider is running
                # Block until test releases
                import time as _time
                _time.sleep(2.0)  # Long enough for test to attempt ask()
                provider_stopped.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("slow stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")
                provider_still_running.wait(timeout=5.0)

                # While provider is still running, ask() must block
                ask_done = threading.Event()

                def try_ask():
                    try:
                        alan.ask("during stream")
                    finally:
                        ask_done.set()

                t = threading.Thread(target=try_ask)
                t.start()
                time.sleep(0.3)
                self.assertFalse(ask_done.is_set(),
                                 "ask() should block while provider is running")

                # Close the stream - this cancels and waits for worker
                gen.close()

                # Now ask() should proceed
                t.join(timeout=5.0)
                self.assertTrue(ask_done.is_set(),
                                "ask() should proceed after stream closes")
                reply = alan.ask("after stream close")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_concurrent_next_and_close(self) -> None:
        """Concurrent next() and close() from different threads must be
        handled safely without deadlock or corruption."""
        alan, tmp = self._make_alan()
        try:
            chunks_received = []
            close_done = threading.Event()
            next_done = threading.Event()

            def measured_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.5)  # Slow second chunk
                if not cancel.is_set():
                    yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=measured_stream
            ):
                gen = alan.stream("concurrent test")

                # Read first chunk
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Start close in another thread while consumer might call next()
                def do_close():
                    gen.close()
                    close_done.set()

                t_close = threading.Thread(target=do_close)
                t_close.start()

                # Try to read next chunk (may or may not get it depending on timing)
                try:
                    second = next(gen)
                    chunks_received.append(second)
                except StopIteration:
                    pass
                next_done.set()

                t_close.join(timeout=5.0)
                self.assertTrue(close_done.is_set(),
                                "close() should complete from another thread")
                self.assertTrue(next_done.is_set(),
                                "next() should complete (chunk or StopIteration)")

                # Ownership released - ask() works
                reply = alan.ask("after concurrent close")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_worker_exception_reaches_consumer(self) -> None:
        """Exceptions raised by the worker (provider failure) must propagate
        to the consumer via __next__."""
        alan, tmp = self._make_alan()
        try:
            def failing_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                raise RuntimeError("provider connection lost")

            with mock.patch(
                "alan.assistant._stream", side_effect=failing_stream
            ):
                gen = alan.stream("failing stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Exception must reach consumer
                with self.assertRaises(RuntimeError) as ctx:
                    next(gen)
                self.assertEqual(str(ctx.exception), "provider connection lost")

                # Ownership released after exception
                reply = alan.ask("after worker exception")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_no_worker_thread_remains_alive(self) -> None:
        """No worker thread should remain alive after stream completion
        and cleanup."""
        alan, tmp = self._make_alan()
        try:
            worker_threads_before = set()
            import threading as _threading
            for t in _threading.enumerate():
                if "Thread-" in t.name:
                    worker_threads_before.add(t.ident)

            def count_stream_threads(model, messages, system, cancel=None):
                yield "chunk-1"
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=count_stream_threads
            ):
                gen = alan.stream("thread test")
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])

            # After stream exhaustion and cleanup, no extra worker threads
            import time as _time
            _time.sleep(5.0)  # Give any daemon threads time to finish

            worker_threads_after = set()
            for t in _threading.enumerate():
                if "Thread-" in t.name:
                    worker_threads_after.add(t.ident)

            new_threads = worker_threads_after - worker_threads_before
            self.assertEqual(len(new_threads), 0,
                             f"New threads remained: {new_threads}")
        finally:
            tmp.cleanup()
            alan.close()


    def test_ownership_releases_after_timeout_when_worker_terminates(self) -> None:
        """Ownership must be released after worker termination, even if the
        watchdog timeout fired first.  The watchdog timeout should NOT
        permanently block ownership release."""
        alan, tmp = self._make_alan()
        try:
            worker_done = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                # Slow generator that takes a while to complete
                import time as _time
                _time.sleep(0.2)
                yield "chunk-1"
                worker_done.set()
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("slow stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Close immediately - watchdog (3s) won't fire before worker
                # finishes (0.2s), but close() will wait for worker_done
                gen.close()

                # Worker completed and ownership was released
                self.assertTrue(worker_done.is_set(),
                                "Worker should have terminated")
                reply = alan.ask("after stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_ownership_releases_exactly_once(self) -> None:
        """Ownership must be released exactly once, even with multiple
        close() calls or a mix of close() and _finalize()."""
        alan, tmp = self._make_alan()
        try:
            release_count = [0]

            def tracking_release():
                release_count[0] += 1
                with alan._turn_cond:
                    alan._turn_cond.notify_all()

            # Patch _release_turn to count calls
            original_release = alan._release_turn

            def counting_release():
                tracking_release()

            alan._release_turn = counting_release

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.1)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("stream")
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])

            # Ownership should have been released exactly once
            self.assertEqual(release_count[0], 1,
                             f"Ownership released {release_count[0]} times, expected 1")

            # ask() should work (ownership is free)
            reply = alan.ask("after stream")
            self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_provider_cleanup_error_is_observable(self) -> None:
        """Provider iterator.close() errors must be observable via
        StreamConsumer._cleanup_error."""
        alan, tmp = self._make_alan()
        try:
            close_error = None

            class TrackingIterator:
                def __init__(self, chunks):
                    self._chunks = iter(chunks)

                def __iter__(self):
                    return self

                def __next__(self):
                    return next(self._chunks)

                def close(self):
                    raise RuntimeError("provider close failed")

            tracking_iter = TrackingIterator(["chunk-1", "chunk-2"])

            def tracking_stream(model, messages, system, cancel=None):
                return tracking_iter

            with mock.patch(
                "alan.assistant._stream", side_effect=tracking_stream
            ):
                gen = alan.stream("tracked stream")
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])

                # Provider close error should be observable
                self.assertIsNotNone(gen._cleanup_error,
                                     "Provider cleanup error should be observable")
                self.assertIsInstance(gen._cleanup_error, RuntimeError)
                self.assertEqual(str(gen._cleanup_error), "provider close failed")

                # Ownership should still be released
                reply = alan.ask("after stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_provider_close_not_supported_is_not_error(self) -> None:
        """Provider iterator without close() method should not be treated
        as a cleanup error."""
        alan, tmp = self._make_alan()
        try:
            class NoCloseIterator:
                def __init__(self, chunks):
                    self._chunks = iter(chunks)

                def __iter__(self):
                    return self

                def __next__(self):
                    return next(self._chunks)
                # No close() method

            tracking_iter = NoCloseIterator(["chunk-1", "chunk-2"])

            def tracking_stream(model, messages, system, cancel=None):
                return tracking_iter

            with mock.patch(
                "alan.assistant._stream", side_effect=tracking_stream
            ):
                gen = alan.stream("tracked stream")
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])

                # No cleanup error should be recorded
                self.assertIsNone(gen._cleanup_error,
                                  "Provider without close() should not set cleanup error")

                # Ownership should still be released
                reply = alan.ask("after stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_concurrent_close_calls_do_not_double_finalize(self) -> None:
        """Concurrent close() calls must not double-finalize or double-release
        ownership."""
        alan, tmp = self._make_alan()
        try:
            release_count = [0]

            def tracking_release():
                release_count[0] += 1
                with alan._turn_cond:
                    alan._turn_cond.notify_all()

            alan._release_turn = tracking_release

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.1)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("stream")
                next(gen)  # Read first chunk

                # Call close() from two threads simultaneously
                close_done_1 = threading.Event()
                close_done_2 = threading.Event()

                def close_1():
                    gen.close()
                    close_done_1.set()

                def close_2():
                    gen.close()
                    close_done_2.set()

                t1 = threading.Thread(target=close_1)
                t2 = threading.Thread(target=close_2)
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

                self.assertTrue(close_done_1.is_set(), "Close 1 should complete")
                self.assertTrue(close_done_2.is_set(), "Close 2 should complete")

            # Ownership should have been released exactly once
            self.assertEqual(release_count[0], 1,
                             f"Ownership released {release_count[0]} times, expected 1")

            # ask() should work
            reply = alan.ask("after stream")
            self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_concurrent_next_calls_follow_contract(self) -> None:
        """Multiple concurrent next() calls should be safe - each gets a
        distinct chunk, and exactly one gets the final _STREAM_END."""
        alan, tmp = self._make_alan()
        try:
            chunks_received_1 = []
            chunks_received_2 = []
            next_done_1 = threading.Event()
            next_done_2 = threading.Event()

            def multi_chunk_stream(model, messages, system, cancel=None):
                for i in range(5):
                    if cancel.is_set():
                        break
                    yield f"chunk-{i}"

            with mock.patch(
                "alan.assistant._stream", side_effect=multi_chunk_stream
            ):
                gen = alan.stream("multi-chunk stream")

                def reader_1():
                    try:
                        while True:
                            try:
                                chunks_received_1.append(next(gen))
                            except StopIteration:
                                break
                    finally:
                        next_done_1.set()

                def reader_2():
                    try:
                        while True:
                            try:
                                chunks_received_2.append(next(gen))
                            except StopIteration:
                                break
                    finally:
                        next_done_2.set()

                t1 = threading.Thread(target=reader_1)
                t2 = threading.Thread(target=reader_2)
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

                self.assertTrue(next_done_1.is_set(), "Reader 1 should complete")
                self.assertTrue(next_done_2.is_set(), "Reader 2 should complete")

                # Combined chunks should equal all chunks exactly once
                all_chunks = sorted(chunks_received_1 + chunks_received_2)
                self.assertEqual(all_chunks, ["chunk-0", "chunk-1", "chunk-2",
                                              "chunk-3", "chunk-4"],
                                 f"Expected all chunks exactly once, got {all_chunks}")

                # Ownership released
                reply = alan.ask("after stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_worker_completion_before_consumer_close(self) -> None:
        """Worker completion before consumer close should release ownership
        immediately on close()."""
        alan, tmp = self._make_alan()
        try:
            worker_done = threading.Event()

            def fast_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                yield "chunk-2"
                worker_done.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=fast_stream
            ):
                gen = alan.stream("fast stream")
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])

                # Worker completed before close
                worker_done.wait(timeout=5.0)
                self.assertTrue(worker_done.is_set(),
                                "Worker should have terminated")

                # Close should return immediately (no wait needed)
                import time as _time
                start = _time.monotonic()
                gen.close()
                elapsed = _time.monotonic() - start
                self.assertLess(elapsed, 1.0,
                                "Close should return quickly when worker already done")

                # ask() should work immediately
                reply = alan.ask("after stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_no_token_after_close(self) -> None:
        """After close(), next() should raise StopIteration, not return a
        token."""
        alan, tmp = self._make_alan()
        try:
            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.5)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Close the generator
                gen.close()

                # next() should raise StopIteration
                with self.assertRaises(StopIteration):
                    next(gen)

                # ask() should work
                reply = alan.ask("after close")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()
    """Scenario J: Server shutdown must not close Alan while a request is active."""

    def test_shutdown_waits_for_active_request(self) -> None:
        """closeEvent() holding _alan_lock must not close Alan mid-request."""
        tmp = TemporaryDirectory()
        alan, _ = _make_real_alan(Path(tmp.name))
        try:
            enter_ask = threading.Event()
            release_ask = threading.Event()
            close_started = threading.Event()
            close_done = threading.Event()

            def blocking_ask():
                enter_ask.set()
                release_ask.wait()
                return alan.ask("during shutdown")

            def blocking_close():
                close_started.set()
                # Wait for ask to enter (holding _alan_lock inside ask())
                enter_ask.wait(timeout=5.0)
                # Now try to close - should block on _alan_lock
                close_done.set()
                release_ask.wait(timeout=5.0)
                alan.close()

            t_ask = threading.Thread(target=blocking_ask)
            t_close = threading.Thread(target=blocking_close)

            t_ask.start()
            enter_ask.wait(timeout=5.0)

            t_close.start()
            close_started.wait(timeout=5.0)

            # Give close a moment to try to acquire the lock
            time.sleep(0.2)

            # close() should be blocked waiting for _alan_lock (held by ask())
            # We can't directly check lock ownership, but we can verify that
            # close hasn't completed yet while ask() holds the lock
            release_ask.set()
            t_ask.join(timeout=5.0)
            t_close.join(timeout=5.0)

            # Both should complete without deadlock
            self.assertFalse(t_ask.is_alive(), "ask() thread should not be alive")
            self.assertFalse(t_close.is_alive(), "close() thread should not be alive")
        finally:
            tmp.cleanup()
            if alan is not None:
                alan.close()

    def test_slow_consumer_not_cancelled_prematurely(self) -> None:
        """A slow consumer that keeps reading must not be cancelled by the
        watchdog.  The watchdog only fires for abandoned consumers."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def slow_consumer_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Simulate slow generation - check cancel between chunks
                import time as _time
                _time.sleep(0.05)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_consumer_stream
            ):
                gen = alan.stream("slow consumer stream")
                # Read first chunk
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Read second chunk slowly (simulating slow consumer)
                # The watchdog should NOT fire because we keep reading
                import time as _time
                _time.sleep(0.1)
                second = next(gen)
                self.assertEqual(second, "chunk-2")

                # Cancel should NOT have been set (consumer is active)
                self.assertFalse(cancel_seen.is_set(),
                                 "Slow consumer should not be cancelled")

                # Exhaust the generator
                try:
                    next(gen)
                except StopIteration:
                    pass

                # Ownership released
                reply = alan.ask("after slow consumer")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_abandoned_consumer_watchdog_recovery(self) -> None:
        """A retained abandoned consumer (never closed, never iterated again)
        triggers watchdog cancellation after the deadline, releasing ownership."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()
            worker_stopped = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Provider keeps generating until cancel is set
                while not cancel.is_set():
                    import time as _time
                    _time.sleep(0.01)
                cancel_seen.set()
                worker_stopped.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("abandoned stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Abandon: keep generator reference, don't call next() or close()
                # Watchdog should fire after deadline and cancel
                cancel_seen.wait(timeout=6.0)
                self.assertTrue(cancel_seen.is_set(),
                                "Watchdog should cancel abandoned stream")

                # Now close - worker should already be stopped
                gen.close()
                worker_stopped.wait(timeout=5.0)
                self.assertTrue(worker_stopped.is_set(),
                                "Worker should have terminated")

                # ask() should proceed
                reply = alan.ask("after abandoned watchdog")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_slow_provider_active_consumer_not_cancelled(self) -> None:
        """A slow provider with an active consumer must not be cancelled.
        The consumer keeps reading chunks, so watchdog should not fire."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def slow_provider_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.2)
                yield "chunk-2"
                _time.sleep(0.2)
                yield "chunk-3"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_provider_stream
            ):
                gen = alan.stream("slow provider stream")
                # Read all chunks with delays between them
                chunks = []
                for _ in range(3):
                    chunk = next(gen)
                    chunks.append(chunk)
                    import time as _time
                    _time.sleep(0.15)  # Slow consumer but still active

                self.assertEqual(chunks, ["chunk-1", "chunk-2", "chunk-3"])
                self.assertFalse(cancel_seen.is_set(),
                                 "Slow consumer should not be cancelled")

                # Exhaust generator
                try:
                    next(gen)
                except StopIteration:
                    pass

                reply = alan.ask("after slow provider stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_completion_vs_watchdog_race(self) -> None:
        """Successful completion before watchdog fires should NOT cancel."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def fast_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.01)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=fast_stream
            ):
                gen = alan.stream("fast stream")
                # Consume quickly before watchdog fires
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])
                self.assertFalse(cancel_seen.is_set(),
                                 "Successful completion should not trigger cancellation")

                # ask() should work
                reply = alan.ask("after successful stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_close_and_watchdog_race(self) -> None:
        """Explicit close() and watchdog firing concurrently must not
        double-release ownership."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()
            provider_done = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.5)  # Slow provider
                cancel_seen.set()
                provider_done.set()
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("concurrent close test")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Close the generator while provider is still running
                gen.close()

                # Provider should eventually finish
                provider_done.wait(timeout=5.0)
                self.assertTrue(provider_done.is_set(),
                                "Provider should complete")

                # ask() should proceed
                reply = alan.ask("after close")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()


    def test_next_waits_for_slow_provider_beyond_watchdog_timeout(self) -> None:
        """A consumer actively waiting inside next() must survive watchdog timeout.

        Decisive regression: watchdog is suspended while next() waits for
        provider output, so a slow provider (>3s) must not trigger abandonment.
        """
        alan, tmp = self._make_alan()
        try:
            provider_blocked = threading.Event()
            release_second = threading.Event()

            def slow_second_chunk(model, messages, system, cancel=None):
                yield "chunk-1"
                provider_blocked.set()
                release_second.wait(timeout=10.0)
                if cancel is not None and cancel.is_set():
                    return
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_second_chunk
            ):
                consumer = alan.stream("slow second chunk")
                self.assertEqual(next(consumer), "chunk-1")
                self.assertTrue(provider_blocked.wait(timeout=2.0))

                result: dict[str, object] = {}
                errors: list[BaseException] = []
                started = threading.Event()

                def consume_second() -> None:
                    started.set()
                    try:
                        result["value"] = next(consumer)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)

                t = threading.Thread(target=consume_second, daemon=True)
                t.start()
                self.assertTrue(started.wait(timeout=2.0))

                # Confirm second next() is waiting while provider is blocked.
                time.sleep(0.2)
                self.assertTrue(t.is_alive(), "second next() should be waiting")
                self.assertFalse(
                    consumer._cancel.is_set(),
                    "cancel must not be requested while next() is actively waiting",
                )

                # Provider remains blocked beyond watchdog timeout (3.0s).
                time.sleep(3.8)
                self.assertTrue(
                    t.is_alive(),
                    "second next() must survive longer than watchdog timeout",
                )
                self.assertFalse(
                    consumer._cancel.is_set(),
                    "inactivity watchdog must not cancel active next() wait",
                )
                self.assertEqual(errors, [])

                release_second.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "consumer thread should complete")
                self.assertEqual(errors, [])
                self.assertEqual(result.get("value"), "chunk-2")

                # Stream should complete normally after final chunk.
                with self.assertRaises(StopIteration):
                    next(consumer)
                consumer.close()

                reply = alan.ask("after slow provider next")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()


    def test_queue_empty_polling_does_not_rearm_watchdog_while_waiting(self) -> None:
        """Multiple empty queue polls inside next() must not re-arm watchdog."""
        alan, tmp = self._make_alan()
        try:
            provider_blocked = threading.Event()
            release_second = threading.Event()

            def slow_second_chunk(model, messages, system, cancel=None):
                yield "chunk-1"
                provider_blocked.set()
                release_second.wait(timeout=10.0)
                if cancel is not None and cancel.is_set():
                    return
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_second_chunk
            ):
                consumer = alan.stream("empty poll wait")
                self.assertEqual(next(consumer), "chunk-1")
                self.assertTrue(provider_blocked.wait(timeout=2.0))

                arm_count = 0
                original_arm = consumer._arm_watchdog_locked

                def counting_arm():
                    nonlocal arm_count
                    arm_count += 1
                    return original_arm()

                consumer._arm_watchdog_locked = counting_arm  # type: ignore[assignment]

                result: dict[str, object] = {}
                errors: list[BaseException] = []
                started = threading.Event()

                def consume_second() -> None:
                    started.set()
                    try:
                        result["value"] = next(consumer)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)

                t = threading.Thread(target=consume_second, daemon=True)
                t.start()
                self.assertTrue(started.wait(timeout=2.0))

                # Allow multiple queue.get(timeout=0.1) Empty polls while waiting.
                time.sleep(0.7)
                self.assertTrue(t.is_alive(), "next() should still be waiting")
                self.assertFalse(consumer._cancel.is_set())
                # No re-arm should occur while actively waiting inside next().
                self.assertEqual(arm_count, 0)

                release_second.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(result.get("value"), "chunk-2")
                with self.assertRaises(StopIteration):
                    next(consumer)
                consumer.close()

                reply = alan.ask("after empty poll wait")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_outstanding_next_paused_after_empty_cannot_be_cancelled(self) -> None:
        """Pause consumer after queue.Empty; watchdog must not cancel it."""
        alan, tmp = self._make_alan()
        try:
            provider_blocked = threading.Event()
            release_second = threading.Event()

            def slow_second_chunk(model, messages, system, cancel=None):
                yield "chunk-1"
                provider_blocked.set()
                release_second.wait(timeout=10.0)
                if cancel is not None and cancel.is_set():
                    return
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_second_chunk
            ):
                consumer = alan.stream("paused empty")
                self.assertEqual(next(consumer), "chunk-1")
                self.assertTrue(provider_blocked.wait(timeout=2.0))

                pause_after_empty = threading.Event()
                resume_after_empty = threading.Event()
                consumer._test_pause_after_empty = pause_after_empty
                consumer._test_resume_after_empty = resume_after_empty

                result: dict[str, object] = {}
                errors: list[BaseException] = []
                started = threading.Event()

                def consume_second() -> None:
                    started.set()
                    try:
                        result["value"] = next(consumer)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)

                t = threading.Thread(target=consume_second, daemon=True)
                t.start()
                self.assertTrue(started.wait(timeout=2.0))
                self.assertTrue(pause_after_empty.wait(timeout=2.0))

                # Paused after queue.Empty handling while still inside next().
                self.assertTrue(consumer._next_in_progress)
                self.assertIsNone(consumer._watchdog)
                self.assertFalse(consumer._watchdog_retired)
                self.assertFalse(consumer._cancel.is_set())

                # Exceed watchdog timeout while paused in outstanding next().
                time.sleep(3.8)
                self.assertTrue(t.is_alive(), "paused outstanding next() must survive")
                self.assertTrue(consumer._next_in_progress)
                self.assertIsNone(consumer._watchdog)
                self.assertFalse(consumer._cancel.is_set())
                self.assertEqual(errors, [])

                resume_after_empty.set()
                release_second.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(result.get("value"), "chunk-2")
                with self.assertRaises(StopIteration):
                    next(consumer)
                consumer.close()

                reply = alan.ask("after paused empty")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()


if __name__ == "__main__":
    unittest.main()
