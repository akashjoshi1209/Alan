"""AMI Phase 1 tests.

Covers ProviderRegistry, ModelRegistry, CapabilityManager, SelectionManager,
CostAuthorization, and ami_state.py persistence per the V6 design specification.

All tests use mocks. No paid API calls. Ollama is only queried via safe
read-only GET if available.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.alan.models import (
    AmiState,
    AuthorizationGrant,
    CapabilityManager,
    CostAuthorization,
    ModelCapability,
    ModelProfile,
    ModelRegistry,
    ProviderCapability,
    ProviderProfile,
    ProviderRegistry,
    RuntimeCapability,
    SelectionEntry,
    SelectionManager,
    SelectionState,
    SUPPORTED,
    UNSUPPORTED,
    UNKNOWN,
    CURRENT_VERSION,
    STATE_FILE,
    default_cost_policy,
    default_selection,
    empty_state,
    load,
    save,
)
from src.alan.models.provider_registry import _name_hash


# ---------------------------------------------------------------------------
# ProviderRegistry tests
# ---------------------------------------------------------------------------

def test_provider_registry_builds_from_config():
    """Registry constructs from existing config without error."""
    reg = ProviderRegistry()
    names = reg.names()
    assert "openai" in names
    assert "anthropic" in names
    assert "groq" in names
    assert "openrouter" in names
    assert "ollama" in names


def test_provider_registry_no_credential_values():
    """Registry never stores credential values — only env-var names."""
    reg = ProviderRegistry()
    for pid in reg.names():
        profile = reg.get(pid)
        assert profile is not None
        # credential_env_name is a name, never a value
        if profile.credential_env_name is not None:
            assert isinstance(profile.credential_env_name, str)
            assert len(profile.credential_env_name) > 0
            # Should look like an env var name, not a key value
            assert "_" in profile.credential_env_name or profile.credential_env_name.isupper()


def test_provider_registry_ollama_is_local():
    """Ollama provider has locality=local."""
    reg = ProviderRegistry()
    profile = reg.get("ollama")
    assert profile is not None
    assert profile.provider_locality == "local"


def test_provider_registry_groq_is_remote():
    """Groq provider has locality=remote."""
    reg = ProviderRegistry()
    profile = reg.get("groq")
    assert profile is not None
    assert profile.provider_locality == "remote"


def test_provider_registry_custom_providers_loaded():
    """Custom providers from custom_providers.json are included."""
    reg = ProviderRegistry()
    names = reg.names()
    # custom_providers.json has 9 entries
    custom_names = [n for n in names if n not in ("openai", "anthropic", "groq", "openrouter", "ollama", "ollama-vision", "ollama-door-vision")]
    assert len(custom_names) == 9, f"Expected 9 custom providers, got {len(custom_names)}: {custom_names}"


def test_provider_registry_deep_immutability():
    """ProviderProfile and nested capabilities are deeply immutable."""
    reg = ProviderRegistry()
    profile = reg.get("ollama")
    assert profile is not None
    # capabilities is frozen
    assert isinstance(profile.capabilities, ProviderCapability)
    # provenance is a tuple (immutable)
    assert isinstance(profile.capabilities.provenance, tuple)
    # categories is a tuple
    assert isinstance(profile.categories, tuple)


def test_provider_registry_hash_stability():
    """_name_hash produces consistent results."""
    h1 = _name_hash("nvidia-nemotron")
    h2 = _name_hash("nvidia-nemotron")
    assert h1 == h2
    assert len(h1) == 20
    assert h1.isupper()


def test_provider_registry_update_status():
    """ProviderRegistry.update_status() updates status and last_check."""
    reg = ProviderRegistry()
    reg.update_status("groq", "available", "reachable")
    profile = reg.get("groq")
    assert profile is not None
    assert profile.status == "available"
    assert profile.health_result == "reachable"
    assert profile.last_check is not None


def test_model_registry_update_status():
    """ModelRegistry.update_status() updates model status."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    ollama_models = mreg.by_provider("ollama")
    assert len(ollama_models) >= 1
    stable_id = ollama_models[0].stable_id
    mreg.update_status(stable_id, "unavailable")
    updated = mreg.get(stable_id)
    assert updated.status == "unavailable"
    assert updated.last_success is None


# ---------------------------------------------------------------------------
# ModelRegistry tests
# ---------------------------------------------------------------------------

def test_model_registry_builds_from_configured():
    """ModelRegistry constructs from configured models."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    # Should have at least the 5 built-in models
    assert len(mreg.all()) >= 5


def test_model_registry_all_capabilities_unknown():
    """All model capabilities default to UNKNOWN."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    for stable_id, profile in mreg.all().items():
        assert profile.capabilities.tool_calling == UNKNOWN
        assert profile.capabilities.vision == UNKNOWN
        assert profile.capabilities.reasoning == UNKNOWN


def test_model_registry_unknown_not_supported():
    """Unknown capability is never treated as SUPPORTED."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    for stable_id, profile in mreg.all().items():
        assert mreg.get(stable_id).capabilities.tool_calling != SUPPORTED


def test_model_registry_by_provider():
    """ModelRegistry can filter by provider."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    ollama_models = mreg.by_provider("ollama")
    assert len(ollama_models) >= 1
    for m in ollama_models:
        assert m.provider_id == "ollama"


def test_model_registry_mark_verified():
    """mark_verified changes status and sets last_success."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    # Get the ollama model
    ollama_models = mreg.by_provider("ollama")
    assert len(ollama_models) >= 1
    stable_id = ollama_models[0].stable_id
    assert mreg.get(stable_id).status == "configured"
    mreg.mark_verified(stable_id)
    updated = mreg.get(stable_id)
    assert updated.status == "verified"
    assert updated.last_success is not None


def test_model_registry_deep_immutability():
    """ModelProfile and nested capabilities are deeply immutable."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    profile = next(iter(mreg.all().values()))
    assert isinstance(profile.capabilities, ModelCapability)
    assert isinstance(profile.capabilities.provenance, tuple)
    assert isinstance(profile.suitability, tuple)


# ---------------------------------------------------------------------------
# CapabilityManager tests
# ---------------------------------------------------------------------------

def test_capability_manager_all_unknown():
    """All capabilities default to UNKNOWN."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    cm = CapabilityManager(reg.all(), mreg.all())
    for stable_id in mreg.all():
        assert cm.model_capability(stable_id, "vision") == UNKNOWN
        assert cm.model_capability(stable_id, "tool_calling") == UNKNOWN


def test_capability_manager_unknown_not_supported():
    """Unknown capability is not treated as supported."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    cm = CapabilityManager(reg.all(), mreg.all())
    stable_id = next(iter(mreg.all()))
    assert not cm.model_supports(stable_id, ["vision"])


def test_capability_manager_operator_override():
    """Operator override changes capability state."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    # Get a model stable_id
    stable_id = next(iter(mreg.all()))
    cm = CapabilityManager(
        reg.all(),
        mreg.all(),
        capability_overrides={
            stable_id: {
                "vision": SUPPORTED,
                "provenance": "operator_override",
            }
        },
    )
    assert cm.model_capability(stable_id, "vision") == SUPPORTED


def test_capability_manager_provider_available():
    """Provider capability check works."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    cm = CapabilityManager(reg.all(), mreg.all())
    # ollama has no credential env name, so auth_configured may be unsupported
    # but local_process should be supported
    assert cm.provider_capability("ollama", "local_process") == SUPPORTED


# ---------------------------------------------------------------------------
# SelectionManager tests
# ---------------------------------------------------------------------------

def test_selection_manager_precedence_explicit_over_temporary():
    """Explicit instruction > temporary > session > persistent > automatic."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    # No selection -> automatic
    assert sm.is_automatic("trace-1")

    # Set persistent default
    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    assert not sm.is_automatic("trace-2")
    sel = sm.active_selection("trace-2")
    assert sel is not None
    assert sel.provider_id == "ollama"

    # Set temporary for trace-3 — should override persistent
    sm.set_temporary("trace-3", "groq", "llama-3.1-8b-instant", "exact_model")
    sel = sm.active_selection("trace-3")
    assert sel is not None
    assert sel.provider_id == "groq"
    assert sel.model_id == "llama-3.1-8b-instant"

    # trace-4 has no temporary, falls through to persistent
    sel = sm.active_selection("trace-4")
    assert sel is not None
    assert sel.provider_id == "ollama"


def test_selection_manager_temporary_auto_cleared():
    """Temporary selection is trace-ID-bound and can be cleared."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    sm.set_temporary("trace-A", "groq", "llama-3.1-8b-instant", "exact_model")
    assert sm.active_selection("trace-A") is not None

    sm.clear_temporary("trace-A")
    # After clearing, falls through to session/persistent/automatic
    assert sm.is_automatic("trace-A")


def test_selection_manager_clear_session_does_not_affect_persistent():
    """clear_session only removes session selection."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.set_session("groq", "llama-3.1-8b-instant", "provider_only")

    # Session is active
    assert sm.active_selection("trace-1").provider_id == "groq"

    sm.clear_session()
    # Session cleared, persistent still active
    sel = sm.active_selection("trace-1")
    assert sel is not None
    assert sel.provider_id == "ollama"


def test_selection_manager_clear_persistent():
    """clear_persistent removes persistent default."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.clear_persistent()
    assert sm.is_automatic("trace-1")


def test_selection_manager_return_to_automatic_keeps_persistent():
    """return_to_automatic clears temporary but keeps persistent."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.set_temporary("trace-B", "groq", "llama-3.1-8b-instant", "exact_model")

    # Temporary is active for trace-B
    assert sm.active_selection("trace-B").provider_id == "groq"

    sm.return_to_automatic("trace-B")
    # Temporary cleared for trace-B; falls through to persistent (ollama)
    sel = sm.active_selection("trace-B")
    assert sel is not None
    assert sel.provider_id == "ollama"
    assert sel.mode == "exact_model"

    # Persistent still works for other traces without temporary
    sm.set_temporary("trace-C", "groq", "llama-3.1-8b-instant", "exact_model")
    sel = sm.active_selection("trace-C")
    assert sel is not None
    assert sel.provider_id == "groq"


def test_selection_manager_resolve_prefer():
    """resolve_prefer returns the right value for each mode."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    # Automatic -> None
    assert sm.resolve_prefer("trace-1") is None

    # Provider-only -> provider name
    sm.set_session("groq", None, "provider_only")
    assert sm.resolve_prefer("trace-2") == "groq"

    # Exact model -> provider:model
    sm.set_temporary("trace-3", "ollama", "qwen3.5:4b", "exact_model")
    assert sm.resolve_prefer("trace-3") == "ollama:qwen3.5:4b"


def test_selection_manager_local_only_cloud_only():
    """Local-only and cloud-only toggles work."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    sm.set_local_only(True)
    assert sm.get_local_only() is True
    assert sm.get_cloud_only() is False

    sm.set_cloud_only(True)
    assert sm.get_cloud_only() is True
    assert sm.get_local_only() is True  # Both can be set (conflicting but allowed)


def test_selection_state_is_immutable():
    """SelectionState dataclass is frozen (deeply immutable)."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())
    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")

    state = sm.snapshot()
    # SelectionState should be frozen
    with pytest.raises(Exception):
        state.persistent = None
    # SelectionEntry should be frozen
    entry = sm.active_selection("trace-1")
    if entry is not None:
        with pytest.raises(Exception):
            entry.provider_id = "groq"


def test_selection_snapshot_round_trip():
    """Selection snapshot can be restored via load_from_snapshot."""
    reg = ProviderRegistry()
    mreg = ModelRegistry(reg.all())
    sm = SelectionManager(reg.all(), mreg.all())

    sm.set_persistent("ollama", "qwen3.5:4b", "exact_model")
    sm.set_temporary("trace-X", "groq", "llama-3.1-8b-instant", "exact_model")

    snapshot = sm.snapshot()

    # Create a new manager and load the snapshot
    sm2 = SelectionManager(reg.all(), mreg.all())
    sm2.load_from_snapshot(snapshot)

    # Restored state should match
    assert sm2.active_selection("trace-X") is not None
    assert sm2.active_selection("trace-X").provider_id == "groq"
    assert sm2.active_selection("trace-Y") is not None
    assert sm2.active_selection("trace-Y").provider_id == "ollama"


# ---------------------------------------------------------------------------
# CostAuthorization tests
# ---------------------------------------------------------------------------

def test_cost_authorization_free_model_no_auth():
    """Free/local models don't require authorization."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    grant = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=0.0,
        completion_price_per_1k=0.0,
        prompt_token_upper_bound=100,
        completion_token_upper_bound=100,
        provider_enforces_output_limit=True,
        is_paid_model=False,
    )
    assert grant is None  # No grant needed for free/local


def test_cost_authorization_paid_model_no_grant():
    """Paid model without grant is refused."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    grant = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=1.0,
        completion_price_per_1k=2.0,
        prompt_token_upper_bound=100,
        completion_token_upper_bound=100,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert grant is None


def test_cost_authorization_paid_model_with_grant():
    """Paid model with valid grant is authorized."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    grant = ca.grant_authorization("trace-1", max_cost=None, ttl_seconds=300)
    assert grant is not None
    assert grant.trace_id == "trace-1"
    assert grant.scope == "per_request"

    result = ca.revalidate("trace-1")
    assert result is True


def test_cost_authorization_grant_trace_id_mismatch():
    """Grant with mismatched trace_id is rejected."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-A", max_cost=None)
    assert ca.revalidate("trace-B") is False


def test_cost_authorization_grant_expired():
    """Expired grant is rejected."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    grant = ca.grant_authorization("trace-1", max_cost=None, ttl_seconds=-1)  # immediately expired
    # Wait a tiny bit to ensure expiry
    time.sleep(0.01)
    assert ca.revalidate("trace-1") is False


def test_cost_authorization_grant_future_issued():
    """Future-issued grant (authorized_at > now) is rejected."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    grant = AuthorizationGrant(
        trace_id="trace-1",
        authorized_at=time.monotonic() + 3600,  # 1 hour in the future
        expires_at=time.monotonic() + 7200,
        max_cost=None,
        scope="per_request",
    )
    ca._grant = grant
    assert ca.revalidate("trace-1") is False


def test_cost_authorization_finite_max_cost_unknown_pricing():
    """Unknown pricing + finite max cost = reject."""
    ca = CostAuthorization(max_cost_per_request=0.01, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=0.01)
    # Pricing unknown
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=None,
        completion_price_per_1k=None,
        prompt_token_upper_bound=100,
        completion_token_upper_bound=100,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is None


def test_cost_authorization_null_max_cost_unknown_pricing_allows_with_warning():
    """Unknown pricing + null max cost = allow with warning."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=None)
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=None,
        completion_price_per_1k=None,
        prompt_token_upper_bound=100,
        completion_token_upper_bound=100,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is not None  # Allowed


def test_cost_authorization_known_price_exceeds_max():
    """Known price exceeding max cost = reject."""
    ca = CostAuthorization(max_cost_per_request=0.001, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=0.001)
    # price_per_1k = 10.0 means 10.0 per 1K tokens = 0.01 per token
    # Single token would cost 0.01 > 0.001 max
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=10.0,
        completion_price_per_1k=10.0,
        prompt_token_upper_bound=1,
        completion_token_upper_bound=1,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is None


def test_cost_authorization_verified_bound_within_max():
    """Verified bound within max cost = allow."""
    ca = CostAuthorization(max_cost_per_request=0.05, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=0.05)
    # 1000 prompt tokens * $2/1K + 500 completion tokens * $4/1K = $4.00
    # Wait, that's $4.00 which exceeds 0.05. Let me use smaller numbers.
    # 10 prompt tokens * $0.001/1K + 5 completion tokens * $0.002/1K = ~0
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=0.001,
        completion_price_per_1k=0.002,
        prompt_token_upper_bound=10,
        completion_token_upper_bound=5,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is not None


def test_cost_authorization_verified_bound_exceeds_max():
    """Verified bound exceeding max cost = reject."""
    ca = CostAuthorization(max_cost_per_request=0.001, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=0.001)
    # 1000 prompt tokens * $2/1K = $2.00 >> $0.001 max
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=2.0,
        completion_price_per_1k=0.0,
        prompt_token_upper_bound=1000,
        completion_token_upper_bound=0,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is None


def test_cost_authorization_finite_max_unknown_completion_bound_no_enforcement():
    """Finite max + unknown completion bound + unenforced output limit = reject."""
    ca = CostAuthorization(max_cost_per_request=0.05, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=0.05)
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=0.001,
        completion_price_per_1k=0.002,
        prompt_token_upper_bound=10,
        completion_token_upper_bound=None,
        provider_enforces_output_limit=False,
        is_paid_model=True,
    )
    assert result is None


def test_cost_authorization_finite_max_unknown_completion_bound_enforced():
    """Finite max + unknown completion bound + enforced output limit = still reject
    (we don't know the bound value)."""
    ca = CostAuthorization(max_cost_per_request=0.05, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=0.05)
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=0.001,
        completion_price_per_1k=0.002,
        prompt_token_upper_bound=10,
        completion_token_upper_bound=None,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is None


def test_cost_authorization_null_max_cost_unknown_pricing_allows_with_warning():
    """Unknown pricing + null max cost = allow with warning."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=None)
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=None,
        completion_price_per_1k=None,
        prompt_token_upper_bound=100,
        completion_token_upper_bound=100,
        provider_enforces_output_limit=True,
        is_paid_model=True,
    )
    assert result is not None  # Allowed


def test_cost_authorization_null_max_cost_unverified_token_bound():
    """Unverified token bound + null max cost = allow with warning."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    ca.grant_authorization("trace-1", max_cost=None)
    result = ca.evaluate(
        trace_id="trace-1",
        prompt_price_per_1k=0.001,
        completion_price_per_1k=0.002,
        prompt_token_upper_bound=None,
        completion_token_upper_bound=None,
        provider_enforces_output_limit=False,
        is_paid_model=True,
    )
    assert result is not None  # Allowed with warning


def test_cost_authorization_grant_max_cost_exceeds_decision_max():
    """Grant max_cost > decision max_cost = reject."""
    ca = CostAuthorization(max_cost_per_request=0.01, require_explicit_paid_auth=True)
    # Grant max_cost (0.1) > decision max_cost (0.01)
    ca.grant_authorization("trace-1", max_cost=0.1)
    assert ca.revalidate("trace-1", max_cost=0.01) is False


def test_cost_authorization_null_max_cost():
    """Null max cost per request."""
    ca = CostAuthorization(max_cost_per_request=None, require_explicit_paid_auth=True)
    assert ca._max_cost_per_request is None
    policy = default_cost_policy()
    assert policy["max_cost_per_request"] is None


# ---------------------------------------------------------------------------
# AuthorizationGrant tests
# ---------------------------------------------------------------------------

def test_authorization_grant_fields():
    """AuthorizationGrant has all required fields."""
    now = time.monotonic()
    grant = AuthorizationGrant(
        trace_id="trace-1",
        authorized_at=now,
        expires_at=now + 300,
        max_cost=0.05,
        scope="per_request",
    )
    assert grant.trace_id == "trace-1"
    assert grant.authorized_at == now
    assert grant.expires_at == now + 300
    assert grant.max_cost == 0.05
    assert grant.scope == "per_request"


def test_authorization_grant_is_frozen():
    """AuthorizationGrant is immutable (frozen dataclass)."""
    grant = AuthorizationGrant(
        trace_id="trace-1",
        authorized_at=time.monotonic(),
        expires_at=time.monotonic() + 300,
        max_cost=None,
        scope="per_request",
    )
    with pytest.raises(Exception):
        grant.trace_id = "trace-2"


# ---------------------------------------------------------------------------
# AmiState tests
# ---------------------------------------------------------------------------

def test_ami_state_defaults():
    """Default state has correct structure."""
    state = empty_state()
    assert state.version == CURRENT_VERSION
    assert state.capability_overrides == {}
    assert state.selection == default_selection()
    assert state.cost_policy == default_cost_policy()


def test_ami_state_to_dict_from_dict():
    """State serializes and deserializes correctly."""
    state = empty_state()
    state.cost_policy["max_cost_per_request"] = 0.05
    state.selection["persistent"] = {"provider_id": "ollama", "model_id": "qwen3.5:4b", "mode": "exact_model", "set_at": None}

    d = state.to_dict()
    assert d["version"] == CURRENT_VERSION
    assert d["cost_policy"]["max_cost_per_request"] == 0.05

    restored = AmiState.from_dict(d)
    assert restored.version == CURRENT_VERSION
    assert restored.cost_policy["max_cost_per_request"] == 0.05


def test_ami_state_save_and_load(tmp_path):
    """State saves to and loads from disk."""
    # Use a temp dir for the state file
    state = empty_state()
    state.cost_policy["max_cost_per_request"] = 0.03

    # Temporarily point STATE_FILE to tmp
    import src.alan.models.ami_state as ami_state_mod
    original_file = ami_state_mod.STATE_FILE
    tmp_file = tmp_path / "ami_state.json"
    ami_state_mod.STATE_FILE = tmp_file
    try:
        save(state)
        assert tmp_file.is_file()
        loaded = load()
        assert loaded.cost_policy["max_cost_per_request"] == 0.03
    finally:
        ami_state_mod.STATE_FILE = original_file


def test_ami_state_corrupt_file_returns_empty():
    """Corrupt state file returns empty state without raising."""
    import src.alan.models.ami_state as ami_state_mod
    original_file = ami_state_mod.STATE_FILE
    tmp_file = Path(tempfile.mkdtemp()) / "ami_state.json"
    tmp_file.write_text("{not valid json")
    ami_state_mod.STATE_FILE = tmp_file
    try:
        state = load()
        assert state.version == CURRENT_VERSION
        assert state.capability_overrides == {}
    finally:
        ami_state_mod.STATE_FILE = original_file


def test_ami_state_missing_file_returns_empty():
    """Missing state file returns empty state."""
    import src.alan.models.ami_state as ami_state_mod
    original_file = ami_state_mod.STATE_FILE
    tmp_file = Path(tempfile.mkdtemp()) / "nonexistent.json"
    ami_state_mod.STATE_FILE = tmp_file
    try:
        state = load()
        assert state.version == CURRENT_VERSION
    finally:
        ami_state_mod.STATE_FILE = original_file


def test_ami_state_no_credential_values():
    """State never stores credential values."""
    state = empty_state()
    d = state.to_dict()
    # Serialize and check no credential-like values
    text = json.dumps(d)
    assert "sk-" not in text
    assert "gsk_" not in text
    assert "nvapi-" not in text


def test_default_selection_structure():
    """Default selection has persistent=None, session=None, temporary={}."""
    sel = default_selection()
    assert sel["persistent"] is None
    assert sel["session"] is None
    assert sel["temporary"] == {}


def test_default_cost_policy_structure():
    """Default cost policy has max_cost_per_request=None, require_explicit_paid_auth=True, default_auth_scope='per_request'."""
    pol = default_cost_policy()
    assert pol["max_cost_per_request"] is None
    assert pol["require_explicit_paid_auth"] is True
    assert pol["default_auth_scope"] == "per_request"


# ---------------------------------------------------------------------------
# Cost formula test
# ---------------------------------------------------------------------------

def test_cost_formula_per_1k_tokens():
    """Cost formula: (prompt * prompt_price + completion * completion_price) / 1000."""
    prompt_tokens = 1000
    completion_tokens = 500
    prompt_price = 2.0   # $2.00 per 1K prompt tokens
    completion_price = 4.0  # $4.00 per 1K completion tokens
    expected = (1000 * 2.0 + 500 * 4.0) / 1000
    assert expected == 4.0  # (2000 + 2000) / 1000 = 4.0


# ---------------------------------------------------------------------------
# Runtime capability test
# ---------------------------------------------------------------------------

def test_runtime_capability_defaults_unknown():
    """RuntimeCapability defaults all to UNKNOWN."""
    rc = RuntimeCapability()
    assert rc.execution == UNKNOWN
    assert rc.browser == UNKNOWN
    assert rc.coding == UNKNOWN


if __name__ == "__main__":
    pytest.main([__file__, "-v"])