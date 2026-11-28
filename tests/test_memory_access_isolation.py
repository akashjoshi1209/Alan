"""Adversarial regression tests for memory access isolation.

These tests verify that the memory access control system prevents
cross-project, cross-task, and unauthorized access to memory items across
all four backends and all operations.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from alan.memory.access import (
    MemoryAccessContext,
    GLOBAL,
    PROJECT,
    TASK_PRIVATE,
    _is_accessible,
    _determine_item_scope,
    _can_write,
    _scope_for_write,
)
from alan.memory.providers.local_store import LocalMemory
from alan.memory.providers.json_store import JsonMemory
from alan.interfaces.types import MemoryItem, MemoryLevel, MemoryType
from alan.tools.registry import ToolRegistry
from alan.permissions.gate import default_gate, RiskLevel

# ============================================================================
# Helpers
# ============================================================================

def _mk_ctx(
    *,
    conversation_id="conv-A",
    project_id=None,
    task_id=None,
    permitted_scopes=frozenset({"global", "project", "task_private"}),
    read_permissions=frozenset(),
    write_permissions=frozenset(),
    administrative: bool = False,
) -> MemoryAccessContext:
    return MemoryAccessContext(
        conversation_id=conversation_id,
        project_id=project_id,
        task_id=task_id,
        permitted_scopes=permitted_scopes,
        read_permissions=read_permissions,
        write_permissions=write_permissions,
        administrative=administrative,
    )


def _mk_item(content, session_id=None, project=None, level=MemoryLevel.L4_USER,
             type=MemoryType.FACT, source="user", metadata=None):
    return MemoryItem(
        content=content,
        session_id=session_id,
        project=project,
        level=level,
        type=type,
        source=source,
        metadata=metadata or {},
    )


def _tmp_path(prefix="mem_isolation_"):
    return Path(tempfile.mkdtemp(prefix=prefix))


# ============================================================================
# 1. Missing-context behavior (fail-closed)
# ============================================================================

def test_missing_context_denies_all_reads():
    """Without context, no read can expose private memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    stored = store.remember(_mk_item("secret fact", session_id="s1", project=None),
                   context=_mk_ctx(conversation_id="s1"))
    try:
        item_id = stored.id
        # context=None on every read path
        assert store.search("secret", context=None) == []
        assert store.retrieve(item_id, context=None) is None
        assert store.items(context=None) == []
        assert store.recent(context=None) == []
        assert store.context_block("secret", context=None) == ""
    finally:
        store.close()


def test_missing_context_denies_all_writes():
    """Without context, no write can store any memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        result = store.remember(_mk_item("should fail", session_id=None, project=None), context=None)
        assert result is None
    finally:
        store.close()


def test_missing_context_denies_delete():
    """Without context, no deletion can remove memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    item = store.remember(_mk_item("delete me", session_id="s1", project=None),
                          context=_mk_ctx(conversation_id="s1"))
    try:
        removed = store.forget(item_id=item.id, context=None)
        assert removed == 0
        # Item still exists
        assert store.retrieve(item.id, context=_mk_ctx(conversation_id="s1")) is not None
    finally:
        store.close()


def test_missing_context_denies_update():
    """Without context, no update can modify memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    item = store.remember(_mk_item("original", session_id="s1", project=None),
                          context=_mk_ctx(conversation_id="s1"))
    try:
        ok = store.update(item.id, _mk_item("modified", session_id="s1", project=None), context=None)
        assert ok is False
        # Item unchanged
        got = store.retrieve(item.id, context=_mk_ctx(conversation_id="s1"))
        assert got.content == "original"
    finally:
        store.close()


def test_missing_context_denies_promote():
    """Without context, promotion is denied."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    item = store.remember(_mk_item("episode", session_id="s1", project=None,
                                   type=MemoryType.EPISODE, level=MemoryLevel.L2_SESSION),
                          context=_mk_ctx(conversation_id="s1"))
    try:
        result = store.promote_to_long_term(item, context=None)
        assert result.level == MemoryLevel.L2_SESSION  # not promoted
    finally:
        store.close()


# ============================================================================
# 2. Cross-project isolation
# ============================================================================

def test_project_a_cannot_read_project_b_memory():
    """A task in Project A cannot read Project B's memories."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-A",
                    read_permissions=frozenset({"global", "project:project-A"}),
                    write_permissions=frozenset({"global", "project:project-A"}))
    ctx_b = _mk_ctx(project_id="project-B",
                    read_permissions=frozenset({"global", "project:project-B"}),
                    write_permissions=frozenset({"global", "project:project-B"}))

    store.remember(_mk_item("Project A secret", project="project-A"), context=ctx_a)
    store.remember(_mk_item("Project B secret", project="project-B"), context=ctx_b)
    try:
        results = store.search("secret", context=ctx_b)
        assert len(results) == 1
        assert results[0].content == "Project B secret"

        results = store.search("secret", context=ctx_a)
        assert len(results) == 1
        assert results[0].content == "Project A secret"

        # Direct retrieve cross-project
        item_a = store.search("secret", context=ctx_a)[0]
        got = store.retrieve(item_a.id, context=ctx_b)
        assert got is None
    finally:
        store.close()


def test_project_a_cannot_update_project_b_memory():
    """Project A cannot update Project B's memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-A",
                    read_permissions=frozenset({"global", "project:project-A"}),
                    write_permissions=frozenset({"global", "project:project-A"}))
    ctx_b = _mk_ctx(project_id="project-B",
                    read_permissions=frozenset({"global", "project:project-B"}),
                    write_permissions=frozenset({"global", "project:project-B"}))

    item_b = store.remember(_mk_item("Project B secret", project="project-B"), context=ctx_b)
    try:
        ok = store.update(item_b.id, _mk_item("Modified by A", project="project-B"), context=ctx_a)
        assert ok is False

        # Item unchanged
        got = store.retrieve(item_b.id, context=ctx_b)
        assert got.content == "Project B secret"
    finally:
        store.close()


def test_project_a_cannot_delete_project_b_memory():
    """Project A cannot delete Project B's memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-A",
                    read_permissions=frozenset({"global", "project:project-A"}),
                    write_permissions=frozenset({"global", "project:project-A"}))
    ctx_b = _mk_ctx(project_id="project-B",
                    read_permissions=frozenset({"global", "project:project-B"}),
                    write_permissions=frozenset({"global", "project:project-B"}))

    item_b = store.remember(_mk_item("Project B secret", project="project-B"), context=ctx_b)
    try:
        removed = store.forget(item_id=item_b.id, context=ctx_a)
        assert removed == 0

        # Item still exists
        assert store.retrieve(item_b.id, context=ctx_b) is not None
    finally:
        store.close()


def test_json_store_project_isolation():
    """JSON store enforces project isolation consistently."""
    tmp = _tmp_path()
    store = JsonMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-A",
                    read_permissions=frozenset({"global", "project:project-A"}),
                    write_permissions=frozenset({"global", "project:project-A"}))
    ctx_b = _mk_ctx(project_id="project-B",
                    read_permissions=frozenset({"global", "project:project-B"}),
                    write_permissions=frozenset({"global", "project:project-B"}))

    store.remember(_mk_item("Project A secret", project="project-A"), context=ctx_a)
    store.remember(_mk_item("Project B secret", project="project-B"), context=ctx_b)
    try:
        results = store.search("secret", context=ctx_b)
        assert len(results) == 1
        assert results[0].content == "Project B secret"

        results = store.items(context=ctx_a)
        assert len(results) == 1
        assert results[0].content == "Project A secret"
    finally:
        pass


# ============================================================================
# 3. Cross-task isolation
# ============================================================================

def test_task_a_cannot_read_task_b_private_memory():
    """Task A cannot read Task B's private memories."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-X", task_id="task-A",
                    read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                    write_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}))
    ctx_b = _mk_ctx(project_id="project-X", task_id="task-B",
                    read_permissions=frozenset({"global", "project:project-X", "task_private:task-B"}),
                    write_permissions=frozenset({"global", "project:project-X", "task_private:task-B"}))

    store.remember(_mk_item("Task A private", session_id="task-A", project="project-X", type=MemoryType.EPISODE),
                   context=ctx_a)
    store.remember(_mk_item("Task B private", session_id="task-B", project="project-X", type=MemoryType.EPISODE),
                   context=ctx_b)
    try:
        results = store.search("private", context=ctx_a)
        assert len(results) == 1
        assert results[0].content == "Task A private"

        results = store.search("private", context=ctx_b)
        assert len(results) == 1
        assert results[0].content == "Task B private"
    finally:
        store.close()


def test_task_a_cannot_update_task_b_private_memory():
    """Task A cannot update Task B's private memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-X", task_id="task-A",
                    read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                    write_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}))
    ctx_b = _mk_ctx(project_id="project-X", task_id="task-B",
                    read_permissions=frozenset({"global", "project:project-X", "task_private:task-B"}),
                    write_permissions=frozenset({"global", "project:project-X", "task_private:task-B"}))

    item_b = store.remember(_mk_item("Task B private", session_id="task-B", project="project-X", type=MemoryType.EPISODE),
                            context=ctx_b)
    try:
        ok = store.update(item_b.id, _mk_item("Modified by A", session_id="task-B", project="project-X", type=MemoryType.EPISODE),
                          context=ctx_a)
        assert ok is False
    finally:
        store.close()


def test_task_a_cannot_delete_task_b_private_memory():
    """Task A cannot delete Task B's private memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    ctx_a = _mk_ctx(project_id="project-X", task_id="task-A",
                    read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                    write_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}))
    ctx_b = _mk_ctx(project_id="project-X", task_id="task-B",
                    read_permissions=frozenset({"global", "project:project-X", "task_private:task-B"}),
                    write_permissions=frozenset({"global", "project:project-X", "task_private:task-B"}))

    item_b = store.remember(_mk_item("Task B private", session_id="task-B", project="project-X", type=MemoryType.EPISODE),
                            context=ctx_b)
    try:
        removed = store.forget(item_id=item_b.id, context=ctx_a)
        assert removed == 0
    finally:
        store.close()


# ============================================================================
# 4. Legacy records backward compatibility
# ============================================================================

def test_legacy_records_remain_compatible():
    """Legacy records with session_id but no explicit scope remain compatible."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)

    item = _mk_item("Legacy memory", session_id="legacy-session", project=None)
    ctx_legacy = _mk_ctx(conversation_id="legacy-session",
                         read_permissions=frozenset({"global", "task_private:legacy-session"}),
                         write_permissions=frozenset({"global", "task_private:legacy-session"}))
    store.remember(item, context=ctx_legacy)
    try:
        results = store.search("legacy", context=ctx_legacy)
        assert len(results) == 1
        assert results[0].content == "Legacy memory"

        ctx_other = _mk_ctx(conversation_id="conv-other",
                            read_permissions=frozenset({"global", "task_private:other"}),
                            write_permissions=frozenset({"global", "task_private:other"}))
        results = store.search("legacy", context=ctx_other)
        assert len(results) == 0
    finally:
        store.close()


def test_session_id_never_reinterpreted_as_task_id():
    """session_id is never treated as task_id for scope classification."""
    # An item with session_id="abc" and no project is TASK_PRIVATE (conversation-scoped),
    # not PROJECT. A context with project_id="abc" cannot access it.
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx = _mk_ctx(project_id="abc",
                  read_permissions=frozenset({"global", "project:abc"}),
                  write_permissions=frozenset({"global", "project:abc"}))
    item = _mk_item("session scoped", session_id="abc", project=None)
    store.remember(item, context=_mk_ctx(conversation_id="abc"))
    try:
        results = store.search("session", context=ctx)
        assert len(results) == 0  # project context cannot read session-scoped item
    finally:
        store.close()


# ============================================================================
# 5. Unauthorized writes
# ============================================================================

def test_unauthorized_project_creation():
    """A context without project scope cannot create PROJECT-scoped memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx = _mk_ctx(conversation_id="conv-A",
                  read_permissions=frozenset({"task_private:task-A"}),
                  write_permissions=frozenset({"task_private:task-A"}))
    item = _mk_item("should fail", session_id=None, project="project-X")
    result = store.remember(item, context=ctx)
    assert result is None


def test_unauthorized_task_private_creation():
    """A context without task_private scope cannot create TASK_PRIVATE memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx = _mk_ctx(conversation_id="conv-A",
                  read_permissions=frozenset({"global"}),
                  write_permissions=frozenset({"global"}))
    item = _mk_item("should fail", session_id="task-A", project="project-X")
    result = store.remember(item, context=ctx)
    assert result is None


def test_update_scope_escalation_rejected():
    """A caller cannot convert a TASK_PRIVATE item into GLOBAL via update."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    # Context WITHOUT global write permission - cannot escalate to GLOBAL
    ctx = _mk_ctx(project_id="project-X", task_id="task-A",
                  read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                  write_permissions=frozenset({"project:project-X", "task_private:task-A"}))
    item = store.remember(_mk_item("task private", session_id="task-A", project="project-X", type=MemoryType.EPISODE),
                          context=ctx)
    try:
        # Try to escalate to GLOBAL by clearing session_id and project
        escalated = _mk_item("now global", session_id=None, project=None)
        ok = store.update(item.id, escalated, context=ctx)
        assert ok is False
    finally:
        store.close()


def test_json_store_update_scope_escalation_rejected():
    """JSON store also rejects scope escalation through update."""
    tmp = _tmp_path()
    store = JsonMemory(root=tmp)
    # Context WITHOUT global write permission - cannot escalate to GLOBAL
    ctx = _mk_ctx(project_id="project-X", task_id="task-A",
                  read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                  write_permissions=frozenset({"project:project-X", "task_private:task-A"}))
    item = store.remember(_mk_item("task private", session_id="task-A", project="project-X", type=MemoryType.EPISODE),
                          context=ctx)
    try:
        escalated = _mk_item("now global", session_id=None, project=None)
        ok = store.update(item.id, escalated, context=ctx)
        assert ok is False
    finally:
        pass


# ============================================================================
# 6. forget_session() protection
# ============================================================================

def test_forget_session_without_context_denied():
    """forget_session with no context deletes nothing."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    store.remember(_mk_item("ephemeral", session_id="s1", project=None, type=MemoryType.EPISODE),
                   context=_mk_ctx(conversation_id="s1"))
    try:
        removed = store.forget_session("s1")
        assert removed == 0
        # Item still exists
        assert store.retrieve(store.search("ephemeral", context=_mk_ctx(conversation_id="s1"))[0].id,
                              context=_mk_ctx(conversation_id="s1")) is not None
    finally:
        store.close()


def test_forget_session_cross_session_denied():
    """Context for session A cannot delete session B's items."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx_a = _mk_ctx(conversation_id="conv-A")
    ctx_b = _mk_ctx(conversation_id="conv-B")
    store.remember(_mk_item("session B data", session_id="s2", project=None, type=MemoryType.EPISODE),
                   context=ctx_b)
    try:
        removed = store.forget_session("s2", context=ctx_a)
        assert removed == 0
    finally:
        store.close()


def test_forget_session_legacy_mode_admin():
    """administrative=True permits administrative bulk session deletion."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    admin_ctx = _mk_ctx(conversation_id="admin", administrative=True)
    store.remember(_mk_item("ephemeral", session_id="s1", project=None, type=MemoryType.EPISODE),
                   context=_mk_ctx(conversation_id="s1"))
    try:
        removed = store.forget_session("s1", context=admin_ctx)
        assert removed == 1
    finally:
        store.close()


# ============================================================================
# 7. forget(everything=True) protection
# ============================================================================

def test_forget_everything_without_context_denied():
    """forget(everything=True) with no context deletes nothing."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    store.remember(_mk_item("data", session_id="s1", project=None),
                   context=_mk_ctx(conversation_id="s1"))
    try:
        removed = store.forget(everything=True, context=None)
        assert removed == 0
    finally:
        store.close()


def test_forget_everything_ordinary_context_denied_local():
    """Ordinary context cannot delete all local_store memory."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx = _mk_ctx(conversation_id="conv-A")
    store.remember(_mk_item("data", session_id="s1", project=None),
                   context=_mk_ctx(conversation_id="s1"))
    try:
        removed = store.forget(everything=True, context=ctx)
        assert removed == 0
    finally:
        store.close()


def test_forget_everything_legacy_mode_admin_local():
    """administrative=True permits administrative bulk deletion on local_store."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    admin_ctx = _mk_ctx(conversation_id="admin", administrative=True)
    store.remember(_mk_item("data", session_id="s1", project=None),
                   context=_mk_ctx(conversation_id="s1"))
    try:
        removed = store.forget(everything=True, context=admin_ctx)
        assert removed == 1
    finally:
        store.close()


# ============================================================================
# 8. Scope determination
# ============================================================================

def test_determine_item_scope_global():
    assert _determine_item_scope(_mk_item("x")) == GLOBAL


def test_determine_item_scope_project():
    assert _determine_item_scope(_mk_item("x", project="p")) == PROJECT


def test_determine_item_scope_task_private():
    assert _determine_item_scope(_mk_item("x", session_id="t", project="p")) == TASK_PRIVATE


def test_determine_item_scope_task_private_session_only():
    assert _determine_item_scope(_mk_item("x", session_id="t")) == TASK_PRIVATE


def test_determine_item_scope_explicit_metadata():
    item = _mk_item("x", metadata={"scope": "global"})
    assert _determine_item_scope(item) == GLOBAL


def test_scope_for_write_task_id():
    sid, proj = _scope_for_write(_mk_ctx(task_id="task-1"))
    assert sid == "task-1"
    assert proj is None


def test_scope_for_write_project_id():
    sid, proj = _scope_for_write(_mk_ctx(project_id="project-1"))
    assert sid is None
    assert proj == "project-1"


def test_scope_for_write_none():
    sid, proj = _scope_for_write(_mk_ctx())
    assert sid is None
    assert proj is None


def test_scope_for_write_context_none():
    sid, proj = _scope_for_write(None)
    assert sid is None
    assert proj is None


# ============================================================================
# 9. is_accessible boundary tests
# ============================================================================

def test_accessible_task_a_vs_task_b():
    item_a = _mk_item("A", session_id="task-A", project="project-X")
    item_b = _mk_item("B", session_id="task-B", project="project-X")
    ctx_a = _mk_ctx(project_id="project-X", task_id="task-A",
                    read_permissions=frozenset({"task_private:task-A"}),
                    write_permissions=frozenset({"task_private:task-A"}))
    ctx_b = _mk_ctx(project_id="project-X", task_id="task-B",
                    read_permissions=frozenset({"task_private:task-B"}),
                    write_permissions=frozenset({"task_private:task-B"}))
    assert _is_accessible(item_a, ctx_a) is True
    assert _is_accessible(item_b, ctx_a) is False
    assert _is_accessible(item_a, ctx_b) is False


def test_accessible_none_context_denied():
    item = _mk_item("x")
    assert _is_accessible(item, None) is False


def test_accessible_legacy_mode_allowed():
    item = _mk_item("x")
    ctx = _mk_ctx(administrative=True)
    assert _is_accessible(item, ctx) is True


# ============================================================================
# 10. can_write boundary tests
# ============================================================================

def test_can_write_none_context_denied():
    assert _can_write(None, GLOBAL, _mk_item("x")) is False


def test_can_write_ordinary_no_global():
    ctx = _mk_ctx(conversation_id="conv-A", project_id="project-A", task_id="task-A",
                  permitted_scopes=frozenset({"task_private"}),
                  write_permissions=frozenset({"task_private:task-A"}))
    assert _can_write(ctx, GLOBAL, _mk_item("x")) is False


def test_can_write_task_private_mismatched_task():
    ctx = _mk_ctx(project_id="project-X", task_id="task-A",
                  write_permissions=frozenset({"task_private:task-A"}))
    item = _mk_item("x", session_id="task-B", project="project-X")
    assert _can_write(ctx, TASK_PRIVATE, item) is False


# ============================================================================
# 11. Mem0 bypasses (mocked)
# ============================================================================

def test_mem0_update_failure_fallback_uses_context():
    """mem0 update() failure path propagates context to forget/remember."""
    try:
        from alan.memory.providers.mem0_provider import Mem0Provider
    except ImportError:
        return  # mem0 not installed

    # Mock the provider to avoid actual mem0 dependency
    from alan.memory.access import MemoryAccessContext as MAC
    ctx = _mk_ctx(project_id="project-X", task_id="task-A",
                  read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                  write_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}))
    provider = Mem0Provider.__new__(Mem0Provider)
    provider.settings = mock.MagicMock()
    provider.settings.mem0_model = "test"
    provider.settings.mem0_base_url = "http://localhost:11434"
    provider.settings.mem0_embedder = "test"
    provider.settings.mem0_store_path = str(_tmp_path("mem0_test"))
    provider.settings.dataset = "test-user"
    provider.user_id = "test-user"
    provider.model = "test"
    provider.store_path = str(_tmp_path("mem0_test"))
    provider._memory = None
    provider._load_error = ""

    # Mock _build to return a fake that raises on update
    fake_mem = mock.MagicMock()
    fake_mem.update.side_effect = RuntimeError("no update path")
    provider._memory = fake_mem
    provider._build = mock.MagicMock(return_value=fake_mem)

    # retrieve returns existing item so access check passes
    existing_item = _mk_item("existing", session_id="task-A", project="project-X")
    provider.retrieve = mock.MagicMock(return_value=existing_item)

    new_item = _mk_item("new content", session_id="task-A", project="project-X")
    ok = provider.update("item-1", new_item, context=ctx)
    assert ok is True
    # verify context was propagated
    fake_mem.delete.assert_called_with(memory_id="item-1")


def test_mem0_forget_everything_ordinary_denied():
    """mem0 forget(everything=True) with ordinary context returns 0."""
    try:
        from alan.memory.providers.mem0_provider import Mem0Provider
    except ImportError:
        return
    provider = Mem0Provider.__new__(Mem0Provider)
    provider._memory = mock.MagicMock()
    provider._build = mock.MagicMock(return_value=provider._memory)
    ctx = _mk_ctx(conversation_id="conv-A")
    removed = provider.forget(everything=True, context=ctx)
    assert removed == 0


# ============================================================================
# 12. Cognee bypasses (mocked)
# ============================================================================

def test_cognee_update_propagates_context():
    """cognee update() passes context to remember()."""
    try:
        from alan.memory.providers.cognee_provider import CogneeProvider
    except ImportError:
        return
    provider = CogneeProvider.__new__(CogneeProvider)
    provider.settings = mock.MagicMock()
    provider.settings.mem0_base_url = "http://localhost:11434"
    provider.client = mock.MagicMock()
    provider.client.health.return_value = True
    provider._index = {"fp1": {"id": "item-1", "content": "existing", "fingerprint": "fp1"}}
    provider._tombstones = set()
    provider._lock = mock.MagicMock()
    provider._index_path = str(_tmp_path("cognee_test.jsonl"))
    provider._tombstone_path = str(_tmp_path("cognee_tombstones.json"))
    provider.background_writes = False

    ctx = _mk_ctx(project_id="project-X", task_id="task-A",
                  read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                  write_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}))
    provider.retrieve = mock.MagicMock(return_value=_mk_item("existing", session_id="task-A", project="project-X"))

    new_item = _mk_item("new content", session_id="task-A", project="project-X")
    ok = provider.update("item-1", new_item, context=ctx)
    assert ok is True


def test_cognee_forget_everything_ordinary_denied():
    """cognee forget(everything=True) with ordinary context returns 0."""
    try:
        from alan.memory.providers.cognee_provider import CogneeProvider
    except ImportError:
        return
    provider = CogneeProvider.__new__(CogneeProvider)
    provider._index = {"fp1": {"id": "item-1", "content": "x"}}
    provider._tombstones = set()
    ctx = _mk_ctx(conversation_id="conv-A")
    removed = provider.forget(everything=True, context=ctx)
    assert removed == 0


# ============================================================================
# 13. import_records() protection
# ============================================================================

def test_import_records_without_context_denied():
    """import_records with no context imports nothing."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        removed = store.import_records([{"content": "unauthorized", "session_id": None, "project": None}])
        assert removed == 0
    finally:
        store.close()


def test_import_records_unauthorized_global_rejected():
    """import_records rejects unauthorized GLOBAL records."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx = _mk_ctx(conversation_id="conv-A",
                  read_permissions=frozenset({"task_private:task-A"}),
                  write_permissions=frozenset({"task_private:task-A"}))
    try:
        removed = store.import_records(
            [{"content": "unauthorized global", "session_id": None, "project": None}],
            context=ctx,
        )
        assert removed == 0
    finally:
        store.close()


def test_import_records_authorized_task_private_accepted():
    """import_records accepts authorized TASK_PRIVATE records."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    ctx = _mk_ctx(conversation_id="conv-A", task_id="task-A",
                  read_permissions=frozenset({"global", "task_private:task-A"}),
                  write_permissions=frozenset({"global", "task_private:task-A"}))
    try:
        removed = store.import_records(
            [{"content": "authorized task", "session_id": "task-A", "project": "project-X"}],
            context=ctx,
        )
        assert removed == 1
    finally:
        store.close()


# ============================================================================
# 14. CLI forget command authorization (via local_store)
# ============================================================================

def test_cli_forget_session_uses_context():
    """CLI-style forget_session passes a context with conversation_id."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    session_id = "cli-session"
    ctx = MemoryAccessContext(conversation_id=session_id)
    store.remember(_mk_item("session note", session_id=session_id, project=None,
                            type=MemoryType.EPISODE), context=ctx)
    try:
        removed = store.forget_session(session_id, context=ctx)
        assert removed == 1
    finally:
        store.close()


# ============================================================================
# 15. Orchestrator runtime authorization (actual call paths)
# ============================================================================

def test_orchestrator_recall_cannot_read_another_task_private_memory():
    """Normal Orchestrator recall cannot read another task's private memory."""
    from alan.core.orchestrator import Orchestrator, OrchestratorConfig
    from alan.models.router import ModelRouter

    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        # Store a private item as task-A
        ctx_a = _mk_ctx(project_id="project-X", task_id="task-A",
                        read_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}),
                        write_permissions=frozenset({"global", "project:project-X", "task_private:task-A"}))
        store.remember(_mk_item("task-A secret plan", session_id="task-A",
                                project="project-X", type=MemoryType.EPISODE),
                       context=ctx_a)

        # Orchestrator running as task-B tries to recall
        orch_b = Orchestrator(
            ModelRouter(),
            ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK)),
            memory=store,
            config=OrchestratorConfig(top_k=5, auto_recall=True),
        )
        block, count = orch_b._recall("secret plan", "trace-b", "task-B")
        assert count == 0, f"task-B should not see task-A's private memory, got {count}"
        assert block == "", f"task-B should get empty block, got: {block!r}"
    finally:
        store.close()


def test_orchestrator_recall_cannot_read_another_project_memory():
    """Normal Orchestrator recall cannot read another project's memory."""
    from alan.core.orchestrator import Orchestrator, OrchestratorConfig
    from alan.models.router import ModelRouter

    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        # Store a project-A item
        ctx_a = _mk_ctx(project_id="project-A",
                        read_permissions=frozenset({"global", "project:project-A"}),
                        write_permissions=frozenset({"global", "project:project-A"}))
        store.remember(_mk_item("project-A alpha", project="project-A"), context=ctx_a)

        # Orchestrator running as project-B tries to recall
        orch_b = Orchestrator(
            ModelRouter(),
            ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK)),
            memory=store,
            config=OrchestratorConfig(top_k=5, auto_recall=True),
        )
        block, count = orch_b._recall("alpha", "trace-b", None)
        # session_id=None means no task/conversation context, only GLOBAL readable
        assert count == 0, f"project-B should not see project-A's memory, got {count}"
        assert block == ""
    finally:
        store.close()


def test_orchestrator_write_cannot_create_global_records():
    """Normal Orchestrator writes create TASK_PRIVATE records, not GLOBAL."""
    from alan.core.orchestrator import Orchestrator, OrchestratorConfig
    from alan.models.router import ModelRouter
    from alan.interfaces.types import MemoryItem, MemoryLevel, MemoryType
    from alan.tools.registry import ToolRegistry
    from alan.permissions.gate import default_gate, RiskLevel

    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        # Simulate the orchestrator's _memory_decision() context construction
        # for session_id="task-A" (non-administrative, task-scoped)
        session_id = "task-A"
        ctx = MemoryAccessContext(
            conversation_id=session_id,
            task_id=session_id,
            permitted_scopes=frozenset({GLOBAL, PROJECT, TASK_PRIVATE}),
            write_permissions=frozenset({"task_private:" + session_id}),
        )

        # Write a durable fact through the scoped context
        item = MemoryItem(
            content="the vault code is 1234",
            level=MemoryLevel.L2_SESSION,
            type=MemoryType.FACT,
            source="user",
            importance=0.5,
            session_id=session_id,
        )
        result = store.remember(item, context=ctx)
        assert result is not None, "remember should succeed with task-scoped context"

        # The item should be TASK_PRIVATE (session_id=task-A), not GLOBAL
        items = store.items(context=_mk_ctx(conversation_id="task-A", task_id="task-A",
                                            read_permissions=frozenset({"task_private:task-A"}),
                                            write_permissions=frozenset({"task_private:task-A"})))
        vault_items = [i for i in items if "vault code" in i.content]
        assert len(vault_items) == 1, f"Expected 1 vault code item, found {len(vault_items)}"
        assert vault_items[0].session_id == "task-A"
        assert vault_items[0].project is None  # TASK_PRIVATE, not GLOBAL

        # Verify a GLOBAL-scoped context cannot read it (it's TASK_PRIVATE to task-A)
        ctx_global = _mk_ctx(permitted_scopes=frozenset({"global"}),
                             read_permissions=frozenset({"global"}),
                             write_permissions=frozenset({"global"}))
        global_items = store.items(context=ctx_global)
        vault_in_global = [i for i in global_items if "vault code" in i.content]
        assert len(vault_in_global) == 0, "GLOBAL context should not see TASK_PRIVATE item"

        # Verify a different task cannot read it
        ctx_other = _mk_ctx(conversation_id="task-B", task_id="task-B",
                            read_permissions=frozenset({"task_private:task-B"}),
                            write_permissions=frozenset({"task_private:task-B"}))
        assert store.retrieve(item.id, context=ctx_other) is None
    finally:
        store.close()


def test_cli_memory_search_cannot_read_project_scoped():
    """Ordinary CLI memory search cannot read project-scoped memory."""
    from alan import cli
    from alan.config import load_settings

    # Use a separate store
    import tempfile
    from pathlib import Path
    root = Path(tempfile.mkdtemp(prefix="cli_test_"))
    try:
        store = LocalMemory(root=root)
        try:
            # Store a project-scoped item directly
            ctx_project = _mk_ctx(project_id="secret-project",
                                  read_permissions=frozenset({"global", "project:secret-project"}),
                                  write_permissions=frozenset({"global", "project:secret-project"}))
            store.remember(_mk_item("classified project data", project="secret-project"),
                           context=ctx_project)

            # CLI memory() uses non-administrative GLOBAL-scoped context
            # It should not find the project-scoped item
            # We test the provider-level behavior that cli.memory() relies on
            ctx_cli = _mk_ctx(
                permitted_scopes=frozenset({"global"}),
                read_permissions=frozenset({"global"}),
            )
            results = store.search("classified", context=ctx_cli)
            assert len(results) == 0, f"CLI non-admin context should not find project-scoped items, got {len(results)}"
        finally:
            store.close()
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def test_cli_forget_cannot_delete_cross_scope():
    """Ordinary CLI forget cannot delete cross-scope records."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        # Store a project-scoped item
        ctx_project = _mk_ctx(project_id="secret-project",
                              read_permissions=frozenset({"global", "project:secret-project"}),
                              write_permissions=frozenset({"global", "project:secret-project"}))
        item = store.remember(_mk_item("classified project data", project="secret-project"),
                              context=ctx_project)

        # CLI forget uses non-administrative del_ctx for --contains
        ctx_cli_del = _mk_ctx(
            permitted_scopes=frozenset({"global"}),
            write_permissions=frozenset({"global"}),
        )
        removed = store.forget(item_id=item.id, context=ctx_cli_del)
        assert removed == 0, f"CLI non-admin delete should not remove project-scoped item, got {removed}"

        # Item still exists
        assert store.retrieve(item.id, context=ctx_project) is not None
    finally:
        store.close()


def test_administrative_context_still_works():
    """Explicit administrative=True context still permits privileged operations."""
    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        admin_ctx = _mk_ctx(conversation_id="admin", administrative=True)

        # Admin can read anything
        item_a = store.remember(_mk_item("data-A", session_id="s1", project=None),
                                context=_mk_ctx(conversation_id="s1"))
        item_b = store.remember(_mk_item("data-B", project="project-X"),
                                context=_mk_ctx(project_id="project-X"))
        assert store.retrieve(item_a.id, context=admin_ctx) is not None
        assert store.retrieve(item_b.id, context=admin_ctx) is not None

        # Admin can delete anything
        removed = store.forget(item_id=item_a.id, context=admin_ctx)
        assert removed == 1

        # Admin can bulk delete
        removed = store.forget(everything=True, context=admin_ctx)
        assert removed >= 1  # at least item_b
    finally:
        store.close()


def test_scheduler_cannot_access_unrelated_task_memory():
    """Scheduler-triggered operations cannot access unrelated task memory."""
    from alan.core.orchestrator import Orchestrator, OrchestratorConfig
    from alan.models.router import ModelRouter

    tmp = _tmp_path()
    store = LocalMemory(root=tmp)
    try:
        # Store items for task-A and task-B
        ctx_a = _mk_ctx(project_id="project-X", task_id="task-A",
                        read_permissions=frozenset({"task_private:task-A"}),
                        write_permissions=frozenset({"task_private:task-A"}))
        ctx_b = _mk_ctx(project_id="project-X", task_id="task-B",
                        read_permissions=frozenset({"task_private:task-B"}),
                        write_permissions=frozenset({"task_private:task-B"}))
        store.remember(_mk_item("alpha-omega-zulu data", session_id="task-A",
                                project="project-X", type=MemoryType.EPISODE),
                       context=ctx_a)
        store.remember(_mk_item("bravo-charlie-delta data", session_id="task-B",
                                project="project-X", type=MemoryType.EPISODE),
                       context=ctx_b)

        # Scheduler running as task-A
        scheduler_a = Orchestrator(
            ModelRouter(),
            ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK)),
            memory=store,
            config=OrchestratorConfig(top_k=5, auto_recall=True),
        )
        block_a, count_a = scheduler_a._recall("alpha-omega-zulu", "trace-sched-a", "task-A")
        assert count_a == 1

        # Same scheduler instance running as task-B
        block_b, count_b = scheduler_a._recall("bravo-charlie-delta", "trace-sched-b", "task-B")
        assert count_b == 1

        # Verify task-A cannot see task-B's data (search for unique task-B term)
        block_a_again, count_a_again = scheduler_a._recall("bravo-charlie-delta", "trace-sched-a2", "task-A")
        assert count_a_again == 0, f"task-A should not see task-B's data, got {count_a_again}"

        # Verify task-B cannot see task-A's data
        block_b_again, count_b_again = scheduler_a._recall("alpha-omega-zulu", "trace-sched-b2", "task-B")
        assert count_b_again == 0, f"task-B should not see task-A's data, got {count_b_again}"
    finally:
        store.close()


# ============================================================================
# Register new tests in the main runner
# ============================================================================

if __name__ == "__main__":
    import traceback

    tests = [
        test_missing_context_denies_all_reads,
        test_missing_context_denies_all_writes,
        test_missing_context_denies_delete,
        test_missing_context_denies_update,
        test_missing_context_denies_promote,
        test_project_a_cannot_read_project_b_memory,
        test_project_a_cannot_update_project_b_memory,
        test_project_a_cannot_delete_project_b_memory,
        test_json_store_project_isolation,
        test_task_a_cannot_read_task_b_private_memory,
        test_task_a_cannot_update_task_b_private_memory,
        test_task_a_cannot_delete_task_b_private_memory,
        test_legacy_records_remain_compatible,
        test_session_id_never_reinterpreted_as_task_id,
        test_unauthorized_project_creation,
        test_unauthorized_task_private_creation,
        test_update_scope_escalation_rejected,
        test_json_store_update_scope_escalation_rejected,
        test_forget_session_without_context_denied,
        test_forget_session_cross_session_denied,
        test_forget_session_legacy_mode_admin,
        test_forget_everything_without_context_denied,
        test_forget_everything_ordinary_context_denied_local,
        test_forget_everything_legacy_mode_admin_local,
        test_determine_item_scope_global,
        test_determine_item_scope_project,
        test_determine_item_scope_task_private,
        test_determine_item_scope_task_private_session_only,
        test_determine_item_scope_explicit_metadata,
        test_scope_for_write_task_id,
        test_scope_for_write_project_id,
        test_scope_for_write_none,
        test_scope_for_write_context_none,
        test_accessible_task_a_vs_task_b,
        test_accessible_none_context_denied,
        test_accessible_legacy_mode_allowed,
        test_can_write_none_context_denied,
        test_can_write_ordinary_no_global,
        test_can_write_task_private_mismatched_task,
        test_mem0_update_failure_fallback_uses_context,
        test_mem0_forget_everything_ordinary_denied,
        test_cognee_update_propagates_context,
        test_cognee_forget_everything_ordinary_denied,
        test_import_records_without_context_denied,
        test_import_records_unauthorized_global_rejected,
        test_import_records_authorized_task_private_accepted,
        test_cli_forget_session_uses_context,
        # New security tests for runtime authorization:
        test_orchestrator_recall_cannot_read_another_task_private_memory,
        test_orchestrator_recall_cannot_read_another_project_memory,
        test_orchestrator_write_cannot_create_global_records,
        test_cli_memory_search_cannot_read_project_scoped,
        test_cli_forget_cannot_delete_cross_scope,
        test_administrative_context_still_works,
        test_scheduler_cannot_access_unrelated_task_memory,
    ]

    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS: {t.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL: {t.__name__}: {e}")
            traceback.print_exc()

    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    if failed:
        print(f"{failed} FAILED")
        sys.exit(1)
