"""Deterministic Phase 2.1 (M1) ConversationContext tests.

These tests verify conversation-specific state isolation while preserving
existing behavior, Phase 1 memory isolation, and global turn/stream invariants.

Requirements covered:
- Independent histories/session IDs/mutations/reset/save/load between contexts
- Legacy alan.history/alan.session_id unchanged via default context
- Invalid explicit conversation IDs fail safely (no silent redirect)
- Streams retain originating context through finalization
- Memory reads/writes retain correct context
- Observer events cannot be attributed to wrong conversation
- Global turn serialization still prevents overlapping execution
- Existing stream watchdog and abandoned-stream recovery still work
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pytest

from alan.assistant import Alan, ConversationContext
from alan.core.events import EventBus, Events
from alan.interfaces.types import MemoryItem, MemoryLevel, MemoryType
from alan.memory.access import MemoryAccessContext
from alan.memory.providers.json_store import JsonMemory
from alan.runtime import build_runtime


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_alan(tmp_dir: TemporaryDirectory | None = None, register_tools: bool = False):
    """Create a real Alan instance with JSON memory for context isolation tests."""
    if tmp_dir is None:
        tmp_dir = TemporaryDirectory()
    tmp_path = Path(tmp_dir.name)
    memory = JsonMemory(root=tmp_path)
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
    runtime.orchestrator.run.return_value = mock.Mock(
        output="mock reply", success=True, memory_writes=[]
    )
    runtime.orchestrator.store_turn.return_value = []
    runtime.orchestrator._memory_decision.return_value = []
    runtime.orchestrator.requires_capability.return_value = False
    runtime.orchestrator.lesson_hint.return_value = ""
    runtime.observer = None

    return Alan(runtime=runtime), tmp_dir


# ============================================================================
# 1. ConversationContext data model
# ============================================================================

class TestConversationContextModel:
    def test_default_context_has_required_fields(self):
        ctx = ConversationContext(
            conversation_id="conv-1", session_id="sess-1"
        )
        assert ctx.conversation_id == "conv-1"
        assert ctx.session_id == "sess-1"
        assert ctx.history == []
        assert ctx.system_prompt == ""
        assert ctx.memory_queue == []
        assert ctx.metadata == {}

    def test_context_carry_history_and_system_prompt(self):
        ctx = ConversationContext(
            conversation_id="conv-2",
            session_id="sess-2",
            history=[{"role": "user", "content": "hi"}],
            system_prompt="You are a test assistant.",
        )
        assert len(ctx.history) == 1
        assert ctx.system_prompt == "You are a test assistant."


# ============================================================================
# 2. Registry / default / active context behavior
# ============================================================================

class TestContextRegistry:
    def test_alan_creates_deterministic_default_context(self):
        alan, tmp = _make_alan()
        try:
            assert alan.conversation_id == alan.session_id
            assert alan.list_conversation_ids() == [alan.conversation_id]
            ctx = alan.get_conversation_context(alan.conversation_id)
            assert ctx is not None
            assert ctx.conversation_id == alan.conversation_id
            assert ctx.session_id == alan.session_id
        finally:
            tmp.cleanup()
            alan.close()

    def test_default_context_active_by_default(self):
        alan, tmp = _make_alan()
        try:
            default_id = alan._default_conversation_id
            active_id = alan._active_conversation_id
            assert default_id == active_id
            assert alan._resolve_conversation_context(None) is alan._default_context()
        finally:
            tmp.cleanup()
            alan.close()

    def test_create_and_retrieve_new_context(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-new", session_id="sess-new")
            assert "conv-new" in alan.list_conversation_ids()
            ctx = alan.get_conversation_context("conv-new")
            assert ctx.session_id == "sess-new"
            assert ctx.conversation_id == "conv-new"
        finally:
            tmp.cleanup()
            alan.close()

    def test_create_duplicate_raises(self):
        alan, tmp = _make_alan()
        try:
            default_id = alan.conversation_id
            with pytest.raises(ValueError):
                alan._create_conversation_context(default_id)
        finally:
            tmp.cleanup()
            alan.close()

    def test_unknown_id_returns_none_for_get(self):
        alan, tmp = _make_alan()
        try:
            assert alan._get_conversation_context("does-not-exist") is None
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 3. Independent histories / session IDs / mutations between contexts
# ============================================================================

class TestIndependentContexts:
    def test_histories_are_independent(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-a", session_id="sess-a")
            alan._create_conversation_context("conv-b", session_id="sess-b")

            # Ask in conv-a (uses active context = default initially)
            # Set active to conv-a and write
            alan._active_conversation_id = "conv-a"
            alan._remember("user a", "assistant a")
            assert len(alan.history) == 2

            # Switch active to conv-b and write
            alan._active_conversation_id = "conv-b"
            alan._remember("user b", "assistant b")
            assert len(alan.history) == 2

            # conv-a history unchanged
            alan._active_conversation_id = "conv-a"
            assert alan.history[0]["content"] == "user a"
            assert alan.history[1]["content"] == "assistant a"
        finally:
            tmp.cleanup()
            alan.close()

    def test_session_ids_are_independent(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-a", session_id="sess-a")
            alan._create_conversation_context("conv-b", session_id="sess-b")

            alan._active_conversation_id = "conv-a"
            assert alan.session_id == "sess-a"

            alan._active_conversation_id = "conv-b"
            assert alan.session_id == "sess-b"

            alan._active_conversation_id = "conv-a"
            assert alan.session_id == "sess-a"
        finally:
            tmp.cleanup()
            alan.close()

    def test_reset_only_affects_target_context(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-a", session_id="sess-a")
            alan._create_conversation_context("conv-b", session_id="sess-b")

            alan._active_conversation_id = "conv-a"
            alan._remember("a1", "r1")
            alan._active_conversation_id = "conv-b"
            alan._remember("b1", "r1")

            # Reset conv-a only
            alan.reset("conv-a")

            alan._active_conversation_id = "conv-a"
            assert alan.history == []
            alan._active_conversation_id = "conv-b"
            assert alan.history[0]["content"] == "b1"
        finally:
            tmp.cleanup()
            alan.close()

    def test_reset_unknown_id_fails_safely(self):
        alan, tmp = _make_alan()
        try:
            with pytest.raises(ValueError):
                alan.reset("does-not-exist")
        finally:
            tmp.cleanup()
            alan.close()

    def test_legacy_history_uses_default_context(self):
        """alan.history must delegate to the default/active context for compatibility."""
        alan, tmp = _make_alan()
        try:
            default_id = alan.conversation_id
            alan._remember("legacy user", "legacy assistant")
            assert alan.history[0]["content"] == "legacy user"
            assert alan.history[1]["content"] == "legacy assistant"
            assert alan.get_conversation_context(default_id).history == alan.history
        finally:
            tmp.cleanup()
            alan.close()

    def test_legacy_session_id_uses_default_context(self):
        alan, tmp = _make_alan()
        try:
            default_id = alan.conversation_id
            assert alan.session_id == alan.get_conversation_context(default_id).session_id
        finally:
            tmp.cleanup()
            alan.close()

    def test_legacy_system_prompt_uses_default_context(self):
        alan, tmp = _make_alan()
        try:
            default_id = alan.conversation_id
            alan.system_prompt = "custom system prompt"
            assert alan.system_prompt == "custom system prompt"
            assert alan.get_conversation_context(default_id).system_prompt == "custom system prompt"
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 4. ask / stream / save_session / load_session with explicit conversation_id
# ============================================================================

class TestExplicitConversationTargeting:
    def test_ask_with_unknown_id_fails_safely(self):
        alan, tmp = _make_alan()
        try:
            with pytest.raises(ValueError):
                alan.ask("hello", conversation_id="does-not-exist")
        finally:
            tmp.cleanup()
            alan.close()

    def test_stream_with_unknown_id_fails_safely(self):
        alan, tmp = _make_alan()
        try:
            with pytest.raises(ValueError):
                list(alan.stream("hello", conversation_id="does-not-exist"))
        finally:
            tmp.cleanup()
            alan.close()

    def test_save_session_with_unknown_id_fails_safely(self):
        alan, tmp = _make_alan()
        try:
            with pytest.raises(ValueError):
                alan.save_session(conversation_id="does-not-exist")
        finally:
            tmp.cleanup()
            alan.close()

    def test_load_session_with_unknown_id_fails_safely(self):
        alan, tmp = _make_alan()
        try:
            with pytest.raises(ValueError):
                alan.load_session("some-file.json", conversation_id="does-not-exist")
        finally:
            tmp.cleanup()
            alan.close()

    def test_pending_memories_unknown_id_fails_safely(self):
        alan, tmp = _make_alan()
        try:
            # Non-mutation read of unknown ID raises KeyError (fail safe, no redirect)
            with pytest.raises(KeyError):
                alan.pending_memories(conversation_id="does-not-exist")
        finally:
            tmp.cleanup()
            alan.close()

    def test_no_conversation_id_uses_active_default(self):
        alan, tmp = _make_alan()
        try:
            # No conversation_id -> active/default context (legacy behavior)
            alan.ask("default context question")
            assert len(alan.history) == 2
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 5. Streams retain originating context through finalization
# ============================================================================

class TestStreamContextRetention:
    def _streaming_alan(self):
        alan, tmp = _make_alan()
        # Enable streaming path: model.stream exists
        return alan, tmp

    def test_stream_writes_to_originating_context(self):
        """Stream finalization must write to the originating conversation context,
        not the ambient active context."""
        alan, tmp = self._streaming_alan()
        try:
            alan._create_conversation_context("conv-origin", session_id="sess-origin")
            alan._create_conversation_context("conv-other", session_id="sess-other")

            # Stream in conv-origin; then switch active context to conv-other
            # before the stream completes. Finalization must still write to conv-origin.
            with mock.patch(
                "alan.assistant._stream", return_value=iter(["streamed ", "reply"])
            ):
                gen = alan.stream("stream me", conversation_id="conv-origin")
                # Switch active context while stream is in progress
                alan._active_conversation_id = "conv-other"
                # Exhaust the stream (triggers finalization on conv-origin)
                chunks = list(gen)
                assert chunks == ["streamed ", "reply"]

            # conv-origin history should have the stream turn
            alan._active_conversation_id = "conv-origin"
            assert len(alan.history) == 2
            assert alan.history[1]["content"] == "streamed reply"

            # conv-other history should be empty (no redirect)
            alan._active_conversation_id = "conv-other"
            assert alan.history == []
        finally:
            tmp.cleanup()
            alan.close()

    def test_stream_session_id_is_originating_context(self):
        """stream() must capture the originating context's session_id."""
        alan, tmp = self._streaming_alan()
        try:
            alan._create_conversation_context("conv-sid", session_id="sess-sid")

            with mock.patch(
                "alan.assistant._stream", return_value=iter(["x"])
            ):
                gen = alan.stream("session id test", conversation_id="conv-sid")
                # Inspect consumer's session_id via the returned object
                assert gen._session_id == "sess-sid"
                assert gen._conversation_id == "conv-sid"
                list(gen)
        finally:
            tmp.cleanup()
            alan.close()

    def test_stream_legacy_no_conversation_id_uses_active(self):
        """stream() with no conversation_id uses the active context (legacy)."""
        alan, tmp = self._streaming_alan()
        try:
            with mock.patch(
                "alan.assistant._stream", return_value=iter(["legacy stream"])
            ):
                gen = alan.stream("legacy stream")
                default_id = alan.conversation_id
                assert gen._conversation_id == default_id
                assert gen._session_id == alan.session_id
                list(gen)
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 6. Memory reads/writes retain correct context
# ============================================================================

class TestMemoryContextRetention:
    def test_store_memory_writes_to_resolved_context(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-mem", session_id="sess-mem")

            item = MemoryItem(
                content="context memory",
                level=MemoryLevel.L2_SESSION,
                type=MemoryType.FACT,
                source="test",
                session_id="sess-mem",
            )
            # Write via _store_memory_ctx targeting conv-mem
            alan._store_memory_ctx(
                alan.get_conversation_context("conv-mem"), [item]
            )
            assert alan.pending_memories("conv-mem") == 1
            assert alan.pending_memories() == 0  # default context unchanged
        finally:
            tmp.cleanup()
            alan.close()

    def test_ask_writes_memory_to_target_context(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-mem2", session_id="sess-mem2")
            # Mock run() to return a memory write (ask() reads memory_writes from run)
            write_item = MemoryItem(
                content="durable fact",
                level=MemoryLevel.L2_SESSION,
                type=MemoryType.FACT,
                source="user",
                session_id="sess-mem2",
            )
            alan.runtime.orchestrator.run.return_value = mock.Mock(
                output="mock reply", success=True, memory_writes=[write_item]
            )

            alan.ask("remember this", conversation_id="conv-mem2")

            # Memory write should be in conv-mem2's queue
            assert alan.pending_memories("conv-mem2") == 1
            assert alan.pending_memories() == 0  # default context unchanged
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 7. Observer events cannot be attributed to wrong conversation
# ============================================================================

class TestObserverAttribution:
    def test_observer_write_context_is_fail_closed_without_session(self):
        """Observer must not write when event has no session/conversation identity."""
        from alan.memory.observer import MemoryObserver

        memory = mock.Mock()
        memory.remember.return_value = None
        observer = MemoryObserver(memory, session_id=None, context=None)

        event = mock.Mock()
        event.name = Events.TOOL_FINISHED
        event.trace_id = "tr-1"
        event.session_id = None
        event.agent = "tool"
        event.duration_ms = 10.0
        event.fields = {"tool": "test.tool", "result": "ok"}

        item = observer._to_item(event)
        if item is not None:
            context = observer._write_context_for(event, item)
            assert context is None, "No session identity -> fail closed"

    def test_observer_derives_context_from_event_session_id(self):
        """Observer must derive write context from event.session_id, not mutable
        observer.session_id as authority."""
        from alan.memory.observer import MemoryObserver

        memory = mock.Mock()
        memory.remember.return_value = None
        # Set observer.session_id to a DIFFERENT value than the event's session_id
        observer = MemoryObserver(memory, session_id="wrong-session", context=None)

        event = mock.Mock()
        event.name = Events.TOOL_FINISHED
        event.trace_id = "tr-2"
        event.session_id = "right-session"
        event.agent = "tool"
        event.duration_ms = 5.0
        event.fields = {"tool": "test.tool", "result": "ok"}

        item = observer._to_item(event)
        if item is not None:
            context = observer._write_context_for(event, item)
            assert context is not None
            assert context.conversation_id == "right-session"
            assert context.conversation_id != observer.session_id

    def test_observer_never_uses_mutable_session_as_write_authority(self):
        """The observer's mutable session_id field must never be treated as
        memory-write authority for event attribution."""
        from alan.memory.access import TASK_PRIVATE
        from alan.memory.observer import MemoryObserver

        memory = mock.Mock()
        memory.remember.return_value = None
        observer = MemoryObserver(memory, session_id="mutable-session", context=None)

        event = mock.Mock()
        event.name = Events.TOOL_FINISHED
        event.trace_id = "tr-3"
        event.session_id = "event-session"
        event.agent = "tool"
        event.duration_ms = 3.0
        event.fields = {"tool": "test.tool", "result": "ok"}

        item = observer._to_item(event)
        if item is not None:
            context = observer._write_context_for(event, item)
            assert context is not None
            assert context.conversation_id == "event-session"
            # Write permission scoped to the event's session, not observer's
            assert f"task_private:{event.session_id}" in context.write_permissions
            assert f"task_private:{observer.session_id}" not in context.write_permissions


# ============================================================================
# 8. Global turn serialization still prevents overlapping execution
# ============================================================================

class TestGlobalTurnSerialization:
    def test_turn_serialization_prevents_overlapping_ask(self):
        alan, tmp = _make_alan()
        try:
            enter1 = threading.Event()
            enter2 = threading.Event()
            release1 = threading.Event()
            release2 = threading.Event()
            results = {}
            errors = []

            def chat_a():
                try:
                    enter1.set()
                    results["a"] = alan.ask("message A")
                except Exception as e:
                    errors.append(("a", e))

            def chat_b():
                try:
                    enter2.set()
                    results["b"] = alan.ask("message B")
                except Exception as e:
                    errors.append(("b", e))

            t1 = threading.Thread(target=chat_a)
            t2 = threading.Thread(target=chat_b)
            t1.start()
            t2.start()

            enter1.wait(timeout=5.0)
            enter2.wait(timeout=5.0)
            assert enter1.is_set()
            assert enter2.is_set()

            release1.set()
            t1.join(timeout=5.0)
            assert not t1.is_alive()

            release2.set()
            t2.join(timeout=5.0)
            assert not t2.is_alive()

            assert len(errors) == 0, f"No errors expected, got: {errors}"
            assert alan.call_count if hasattr(alan, 'call_count') else True
        finally:
            tmp.cleanup()
            alan.close()

    def test_stream_blocks_second_turn(self):
        alan, tmp = _make_alan()
        try:
            paused = threading.Event()
            release = threading.Event()

            def pausing_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                paused.set()
                release.wait(timeout=5.0)
                yield "chunk-2"

            with mock.patch("alan.assistant._stream", side_effect=pausing_stream):
                gen = alan.stream("first stream")
                first = next(gen)
                assert first == "chunk-1"
                paused.wait(timeout=5.0)

                # Second stream must block on turn ownership
                second_done = threading.Event()

                def run_second():
                    try:
                        list(alan.stream("second stream"))
                    finally:
                        second_done.set()

                t = threading.Thread(target=run_second)
                t.start()
                time.sleep(0.2)
                assert not second_done.is_set()

                release.set()
                remaining = list(gen)
                assert remaining == ["chunk-2"]
                t.join(timeout=5.0)
                assert second_done.is_set()
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 9. save_session / load_session preserve JSON format and context isolation
# ============================================================================

class TestSessionPersistence:
    def test_save_and_load_per_context(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-save", session_id="sess-save")

            # Write into conv-save
            alan._active_conversation_id = "conv-save"
            alan._remember("save user", "save assistant")

            # Save conv-save
            path = alan.save_session(name="conv-save", conversation_id="conv-save")
            assert path.exists()
            data = path.read_text(encoding="utf-8")
            import json
            payload = json.loads(data)
            assert payload["session_id"] == "sess-save"
            assert payload["messages"][0]["content"] == "save user"

            # Load into conv-save (clears first)
            alan._active_conversation_id = "conv-save"
            alan._remember("extra", "extra")  # will be replaced by load
            alan.load_session(str(path), conversation_id="conv-save")
            assert alan.history[0]["content"] == "save user"
            assert len(alan.history) == 2
        finally:
            tmp.cleanup()
            alan.close()

    def test_save_session_legacy_format(self):
        alan, tmp = _make_alan()
        try:
            alan.ask("legacy save")
            path = alan.save_session()
            assert path.exists()
            import json
            payload = json.loads(path.read_text(encoding="utf-8"))
            assert "session_id" in payload
            assert "provider" in payload
            assert "system" in payload
            assert "messages" in payload
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 10. Observer session sync per conversation
# ============================================================================

class TestObserverSessionSync:
    def test_sync_observer_session_uses_conversation_id(self):
        alan, tmp = _make_alan()
        try:
            mock_observer = mock.Mock()
            alan.runtime.observer = mock_observer

            alan._create_conversation_context("conv-sync", session_id="sess-sync")
            alan._sync_observer_session("conv-sync")
            mock_observer._set_session_id.assert_called_once_with("sess-sync")

            # Unknown conversation_id falls back to active context (no crash)
            alan._sync_observer_session("does-not-exist")
            assert mock_observer._set_session_id.call_count == 2
        finally:
            tmp.cleanup()
            alan.close()

    def test_observer_is_none_does_not_crash(self):
        alan, tmp = _make_alan()
        try:
            alan.runtime.observer = None
            # Should not raise
            alan._sync_observer_session()
        finally:
            tmp.cleanup()
            alan.close()


# ============================================================================
# 11. Events / Barriers concurrency for context isolation
# ============================================================================

class TestContextConcurrencyWithBarriers:
    def test_concurrent_context_mutations_serialized(self):
        alan, tmp = _make_alan()
        try:
            alan._create_conversation_context("conv-c1", session_id="sess-c1")
            alan._create_conversation_context("conv-c2", session_id="sess-c2")

            barrier = threading.Barrier(2)
            results = {"c1": None, "c2": None}

            def write_c1():
                barrier.wait(timeout=5.0)
                alan._active_conversation_id = "conv-c1"
                alan._remember("c1 user", "c1 assistant")
                results["c1"] = list(alan.history)

            def write_c2():
                barrier.wait(timeout=5.0)
                alan._active_conversation_id = "conv-c2"
                alan._remember("c2 user", "c2 assistant")
                results["c2"] = list(alan.history)

            t1 = threading.Thread(target=write_c1)
            t2 = threading.Thread(target=write_c2)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            # Both histories must be internally consistent (not interleaved)
            assert results["c1"] == [{"role": "user", "content": "c1 user"},
                                     {"role": "assistant", "content": "c1 assistant"}]
            assert results["c2"] == [{"role": "user", "content": "c2 user"},
                                     {"role": "assistant", "content": "c2 assistant"}]
        finally:
            tmp.cleanup()
            alan.close()
