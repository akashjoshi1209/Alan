"""Model Management persistence and selection-scope tests.

Covers the AmiState persistence layer and SelectionManager scope rules:
* Persistent selection survives AmiState save and reload.
* Session selection is memory-only and does not survive a new instance.
* Temporary selection is bound to its trace ID.
* Selection precedence: temporary > session > persistent > automatic.
* Clearing one scope never clears another.
* State writes use atomic write (no leftover .tmp, valid JSON).
* Authorization grants are never persisted.

All tests use isolated temporary state via ``tmp_path`` and never touch the
real ``ami_state.json``. No paid API calls.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from alan.models import (
    AmiState,
    AuthorizationGrant,
    CostAuthorization,
    SelectionEntry,
    SelectionManager,
    SelectionState,
    default_cost_policy,
    default_selection,
    empty_state,
    load,
    save,
)
from alan.models.provider_registry import ProviderRegistry
from alan.models.model_registry import ModelRegistry


def _make_selection_manager():
    """Build a SelectionManager over real provider/model registries."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    return SelectionManager(reg.all(), mreg.all())


# ---------------------------------------------------------------------------
# 1. Persistent selection survives AmiState save and reload
# ---------------------------------------------------------------------------

def test_persistent_selection_survives_save_and_reload(tmp_path, monkeypatch):
    """A persistent selection written into AmiState survives save + reload."""
    import alan.models.ami_state as ami_state_mod

    original = ami_state_mod.STATE_FILE
    tmp_file = tmp_path / "ami_state.json"
    ami_state_mod.STATE_FILE = tmp_file
    try:
        state = empty_state()
        state.selection = {
            "persistent": {
                "provider_id": "ollama",
                "model_id": "qwen3.5:4b",
                "mode": "exact_model",
                "set_at": datetime(2026, 1, 1, 0, 0, 0).isoformat(),
                "trace_id": None,
            },
            "session": None,
            "temporary": {},
        }
        save(state)
        assert tmp_file.is_file(), "state file must be written"

        loaded = load()
        assert loaded.selection["persistent"]["provider_id"] == "ollama"
        assert loaded.selection["persistent"]["model_id"] == "qwen3.5:4b"
        assert loaded.selection["persistent"]["mode"] == "exact_model"
        assert loaded.selection["session"] is None
        assert loaded.selection["temporary"] == {}

        # A fresh SelectionManager restored from the reloaded selection
        # reflects the persistent default (simulating a restart).
        sm = SelectionManager({}, {})
        sm.load_from_snapshot(
            SelectionState(
                persistent=SelectionEntry(
                    provider_id=loaded.selection["persistent"]["provider_id"],
                    model_id=loaded.selection["persistent"]["model_id"],
                    mode=loaded.selection["persistent"]["mode"],
                    set_at=datetime(2026, 1, 1, 0, 0, 0),
                    trace_id=None,
                ),
                session=None,
                temporary=(),
            )
        )
        assert sm.resolve_prefer("trace-any") == "ollama:qwen3.5:4b"
    finally:
        ami_state_mod.STATE_FILE = original


# ---------------------------------------------------------------------------
# 2. Session selection does not survive a new instance / restart
# ---------------------------------------------------------------------------

def test_session_selection_does_not_survive_new_instance():
    """Session selection is memory-only; a new SelectionManager starts empty."""
    sm = _make_selection_manager()
    sm.set_session("groq", "llama-3.1-8b-instant", "provider_only")
    assert sm.resolve_prefer("trace-1") == "groq"

    # New instance = restart: session is not restored.
    sm2 = _make_selection_manager()
    assert sm2.is_automatic("trace-1")
    assert sm2.active_selection("trace-1") is None


# ---------------------------------------------------------------------------
# 3. Temporary selection is bound to its trace ID
# ---------------------------------------------------------------------------

def test_temporary_selection_is_trace_bound():
    """A temporary selection is only active for its own trace ID."""
    sm = _make_selection_manager()
    sm.set_temporary("trace-A", "groq", "llama-3.1-8b-instant", "exact_model")

    assert sm.resolve_prefer("trace-A") == "groq:llama-3.1-8b-instant"
    # A different trace sees no temporary selection.
    assert sm.resolve_prefer("trace-B") is None
    assert sm.is_automatic("trace-B")


# ---------------------------------------------------------------------------
# 4. Selection precedence: temporary > session > persistent > automatic
# ---------------------------------------------------------------------------

def test_selection_precedence_temporary_session_persistent_automatic():
    """Effective selection follows temporary > session > persistent > auto."""
    sm = _make_selection_manager()

    # 1. Automatic by default.
    assert sm.is_automatic("trace-a")

    # 2. Persistent selection.
    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    assert sm.resolve_prefer("trace-b") == "ollama:qwen3.5:4b"

    # 3. Session overrides persistent.
    sm.set_session("groq", "llama-3.1-8b-instant", "provider_only")
    assert sm.resolve_prefer("trace-c") == "groq"  # session wins
    assert sm.resolve_prefer("trace-b") == "groq"  # session now shadows persistent

    # 4. Temporary overrides session, but only for its own trace.
    sm.set_temporary("trace-t", "openai", "gpt-4o-mini", "exact_model")
    assert sm.resolve_prefer("trace-t") == "openai:gpt-4o-mini"  # temporary wins
    assert sm.resolve_prefer("trace-c") == "groq"  # session still active elsewhere

    # 5. Clearing session reveals persistent again.
    sm.clear_session()
    assert sm.resolve_prefer("trace-c") == "ollama:qwen3.5:4b"

    # 6. With nothing left, automatic.
    sm.clear_persistent()
    assert sm.is_automatic("trace-d")


# ---------------------------------------------------------------------------
# 5-7. Clearing one scope never clears another
# ---------------------------------------------------------------------------

def test_clear_temporary_preserves_session_and_persistent():
    sm = _make_selection_manager()
    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.set_session("groq", "llama-3.1-8b-instant", "provider_only")
    sm.set_temporary("trace-t", "openai", "gpt-4o-mini", "exact_model")

    assert sm.resolve_prefer("trace-t") == "openai:gpt-4o-mini"
    sm.clear_temporary("trace-t")

    snap = sm.snapshot()
    assert snap.persistent is not None
    assert snap.persistent.provider_id == "ollama"
    assert snap.session is not None
    assert snap.session.provider_id == "groq"
    # Temporary cleared for its trace; session still active there.
    assert sm.resolve_prefer("trace-t") == "groq"


def test_clear_session_preserves_temporary_and_persistent():
    sm = _make_selection_manager()
    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.set_session("groq", "llama-3.1-8b-instant", "provider_only")
    sm.set_temporary("trace-t", "openai", "gpt-4o-mini", "exact_model")

    sm.clear_session()
    snap = sm.snapshot()
    assert snap.session is None
    assert snap.persistent is not None
    assert snap.persistent.provider_id == "ollama"

    # Temporary still active for its trace.
    assert sm.resolve_prefer("trace-t") == "openai:gpt-4o-mini"
    # Persistent active for traces without temporary.
    assert sm.resolve_prefer("trace-other") == "ollama:qwen3.5:4b"


def test_clear_persistent_preserves_session_and_temporary():
    sm = _make_selection_manager()
    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.set_session("groq", "llama-3.1-8b-instant", "provider_only")
    sm.set_temporary("trace-t", "openai", "gpt-4o-mini", "exact_model")

    sm.clear_persistent()
    snap = sm.snapshot()
    assert snap.persistent is None
    assert snap.session is not None
    assert snap.session.provider_id == "groq"

    # Temporary still active.
    assert sm.resolve_prefer("trace-t") == "openai:gpt-4o-mini"
    # Session active for traces without temporary.
    assert sm.resolve_prefer("trace-other") == "groq"


# ---------------------------------------------------------------------------
# 9. State writes use atomic write (no leftover .tmp, valid JSON)
# ---------------------------------------------------------------------------

def test_save_uses_atomic_write_no_leftover_tmp(tmp_path, monkeypatch):
    """save() writes via temp file + rename; no .tmp left behind."""
    import alan.models.ami_state as ami_state_mod

    original = ami_state_mod.STATE_FILE
    tmp_file = tmp_path / "ami_state.json"
    ami_state_mod.STATE_FILE = tmp_file
    try:
        state = empty_state()
        state.selection = {
            "persistent": {
                "provider_id": "ollama",
                "model_id": "qwen3.5:4b",
                "mode": "exact_model",
                "set_at": datetime(2026, 1, 1, 0, 0, 0).isoformat(),
                "trace_id": None,
            },
            "session": None,
            "temporary": {},
        }
        save(state)

        assert tmp_file.is_file(), "state file must exist after save"
        leftover = tmp_path / "ami_state.json.tmp"
        assert not leftover.is_file(), "no leftover .tmp after atomic rename"

        data = json.loads(tmp_file.read_text(encoding="utf-8"))
        assert data["selection"]["persistent"]["provider_id"] == "ollama"
        assert data["version"] == AmiState.version  # version round-trips
    finally:
        ami_state_mod.STATE_FILE = original


# ---------------------------------------------------------------------------
# 10. Authorization grants are never persisted
# ---------------------------------------------------------------------------

def test_authorization_grants_are_never_persisted(tmp_path, monkeypatch):
    """AmiState carries no authorization-grant data; saved state is grant-free."""
    import alan.models.ami_state as ami_state_mod
    import dataclasses

    original = ami_state_mod.STATE_FILE
    tmp_file = tmp_path / "ami_state.json"
    ami_state_mod.STATE_FILE = tmp_file
    try:
        # AmiState has no authorization-grant field.
        field_names = {f.name for f in dataclasses.fields(AmiState)}
        assert "grants" not in field_names
        assert "authorization_grants" not in field_names

        # default selection / cost policy contain no grant material.
        assert "grant" not in json.dumps(default_selection())
        assert "grant" not in json.dumps(default_cost_policy())

        state = empty_state()
        save(state)
        loaded = load()
        assert loaded.selection == default_selection()
        assert loaded.cost_policy == default_cost_policy()

        # AuthorizationGrant is a runtime-only type (cost_authorization), not
        # part of persistent state.
        grant = AuthorizationGrant(
            trace_id="trace-1",
            authorized_at=0.0,
            expires_at=1.0,
            max_cost=None,
            scope="per_request",
        )
        assert grant.trace_id == "trace-1"
        # Nothing about the grant is written to AmiState.
        d = state.to_dict()
        assert "trace_id" not in json.dumps(d)
        assert "authorized_at" not in json.dumps(d)
    finally:
        ami_state_mod.STATE_FILE = original


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
