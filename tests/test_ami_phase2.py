"""Phase 2 regression tests: model knowledge, dynamic switching, authoritative metadata.

All tests use stubs/mocks. No paid API calls.
"""

from __future__ import annotations

import unittest

from alan.interfaces.model import ModelCategory
from alan.models.capability_manager import (
    SUPPORTED,
    UNKNOWN,
    CapabilityManager,
    ModelCapability,
    ProviderCapability,
)
from alan.models.model_knowledge import ModelKnowledge
from alan.models.model_registry import ModelProfile, ModelRegistry
from alan.models.provider_registry import (
    ProviderProfile,
    ProviderRegistry,
)
from alan.models.router import ModelRouter
from alan.models.selection_manager import SelectionManager


class _StubProviderProfile:
    """Minimal provider profile stub for tests."""

    def __init__(self, name: str, locality: str = "remote", priority: int = 100):
        self.stable_id = name
        self.display_name = name.title()
        self.provider_type = "openai_compatible"
        self.credential_env_name = f"{name.upper()}_API_KEY"
        self.endpoint_ref = None
        self.provider_locality = locality
        self.priority = priority
        self.categories = frozenset({ModelCategory.GENERAL})
        self.capabilities = ProviderCapability(
            network_reachable="supported",
            auth_configured="supported",
            local_process="supported" if locality == "local" else "unknown",
            provenance=(),
        )
        self.status = "configured"
        self.last_check = None
        self.health_result = None


def _make_provider_registry() -> ProviderRegistry:
    """Build a ProviderRegistry with stub profiles (bypasses config loading)."""
    reg = ProviderRegistry.__new__(ProviderRegistry)
    reg._providers = {
        "ollama": _StubProviderProfile("ollama", locality="local", priority=10),
        "groq": _StubProviderProfile("groq", locality="remote", priority=50),
        "openai": _StubProviderProfile("openai", locality="remote", priority=90),
    }
    return reg


def _make_model_registry(providers: ProviderRegistry) -> ModelRegistry:
    """Build a ModelRegistry with stub profiles (bypasses config loading)."""
    reg = ModelRegistry.__new__(ModelRegistry)
    reg._provider_profiles = providers.all()
    reg._models = {
        "ollama-qwen3-5-0-8b": ModelProfile(
            stable_id="ollama-qwen3-5-0-8b",
            display_name="qwen3.5:0.8b",
            provider_id="ollama",
            model_id="qwen3.5:0.8b",
            family="qwen3",
            model_locality="local",
            context_limit=None,
            output_limit=None,
            capabilities=ModelCapability(
                tool_calling=SUPPORTED,
                reasoning=SUPPORTED,
                streaming=SUPPORTED,
                provenance=(),
            ),
            suitability=(),
            measured_toks_per_s=30.0,
            measured_ttft_s=None,
            measured_load_time_s=None,
            measured_latency_s=None,
            cost_per_1k_tokens=None,
            last_success=None,
            status="configured",
            discovery_source="settings",
        ),
        "ollama-qwen3-5-9b": ModelProfile(
            stable_id="ollama-qwen3-5-9b",
            display_name="qwen3.5:9b",
            provider_id="ollama",
            model_id="qwen3.5:9b",
            family="qwen3",
            model_locality="local",
            context_limit=None,
            output_limit=None,
            capabilities=ModelCapability(
                tool_calling=UNKNOWN,
                vision=UNKNOWN,
                audio=UNKNOWN,
                reasoning=SUPPORTED,
                streaming=UNKNOWN,
                structured_output=UNKNOWN,
                provenance=(),
            ),
            suitability=(),
            measured_toks_per_s=6.4,
            measured_ttft_s=None,
            measured_load_time_s=None,
            measured_latency_s=None,
            cost_per_1k_tokens=None,
            last_success=None,
            status="configured",
            discovery_source="settings",
        ),
        "groq-llama-3.1-8b": ModelProfile(
            stable_id="groq-llama-3.1-8b",
            display_name="llama-3.1-8b-instant",
            provider_id="groq",
            model_id="llama-3.1-8b-instant",
            family="llama",
            model_locality="remote",
            context_limit=None,
            output_limit=None,
            capabilities=ModelCapability(
                tool_calling=SUPPORTED,
                streaming=SUPPORTED,
                provenance=(),
            ),
            suitability=(),
            measured_toks_per_s=None,
            measured_ttft_s=None,
            measured_load_time_s=None,
            measured_latency_s=None,
            cost_per_1k_tokens=0.50,
            last_success=None,
            status="configured",
            discovery_source="settings",
        ),
    }
    return reg


def _make_capability_manager(models: ModelRegistry | None = None, providers: ProviderRegistry | None = None) -> CapabilityManager:
    """Build a CapabilityManager with stub registries."""
    cm = CapabilityManager.__new__(CapabilityManager)
    cm._model_profiles = models.all() if models else {}
    cm._provider_profiles = providers.all() if providers else {}
    cm._runtime = None
    return cm


class TestModelKnowledge(unittest.TestCase):
    """Model knowledge queries from actual registry/live metadata."""

    def setUp(self) -> None:
        self.providers = _make_provider_registry()
        self.models = _make_model_registry(self.providers)
        self.caps = _make_capability_manager(self.models, self.providers)
        self.selection = SelectionManager(self.providers.all(), self.models.all())
        self.knowledge = ModelKnowledge(
            self.providers, self.models, self.caps, self.selection
        )

    def test_all_models_returns_all_entries(self) -> None:
        entries = self.knowledge.all_models("tr_1")
        self.assertEqual(len(entries), 3)
        ids = {e.stable_id for e in entries}
        self.assertEqual(
            ids,
            {"ollama-qwen3-5-0-8b", "ollama-qwen3-5-9b", "groq-llama-3.1-8b"},
        )

    def test_get_model_by_stable_id(self) -> None:
        entry = self.knowledge.get_model("ollama-qwen3-5-0-8b", "tr_1")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.provider_id, "ollama")
        self.assertEqual(entry.model_id, "qwen3.5:0.8b")

    def test_get_model_unknown_returns_none(self) -> None:
        self.assertIsNone(self.knowledge.get_model("nonexistent", "tr_1"))

    def test_list_local(self) -> None:
        local = self.knowledge.list_local("tr_1")
        self.assertEqual(len(local), 2)
        for e in local:
            self.assertEqual(e.provider_locality, "local")

    def test_list_cloud(self) -> None:
        cloud = self.knowledge.list_cloud("tr_1")
        self.assertEqual(len(cloud), 1)
        self.assertEqual(cloud[0].provider_id, "groq")

    def test_list_verified_none(self) -> None:
        verified = self.knowledge.list_verified("tr_1")
        self.assertEqual(len(verified), 0)

    def test_list_unverified_all(self) -> None:
        unverified = self.knowledge.list_unverified("tr_1")
        self.assertEqual(len(unverified), 3)

    def test_current_selection_none_before_select(self) -> None:
        self.assertIsNone(self.knowledge.current_selection("tr_1"))

    def test_current_selection_after_select(self) -> None:
        self.selection.set_temporary(
            "tr_1", "ollama", "qwen3.5:0.8b", "exact_model"
        )
        entry = self.knowledge.current_selection("tr_1")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.provider_id, "ollama")
        self.assertEqual(entry.model_id, "qwen3.5:0.8b")
        self.assertTrue(entry.is_currently_selected)

    def test_is_configured_flag(self) -> None:
        entry = self.knowledge.get_model("ollama-qwen3-5-0-8b", "tr_1")
        self.assertTrue(entry.is_configured)

    def test_is_installed_local_flag(self) -> None:
        entry = self.knowledge.get_model("ollama-qwen3-5-0-8b", "tr_1")
        self.assertTrue(entry.is_installed_local)
        entry2 = self.knowledge.get_model("groq-llama-3.1-8b", "tr_1")
        self.assertFalse(entry2.is_installed_local)

    def test_is_catalogued_cloud_flag(self) -> None:
        entry = self.knowledge.get_model("groq-llama-3.1-8b", "tr_1")
        self.assertTrue(entry.is_catalogued_cloud)
        entry2 = self.knowledge.get_model("ollama-qwen3-5-0-8b", "tr_1")
        self.assertFalse(entry2.is_catalogued_cloud)

    def test_capabilities_not_inferred_from_names(self) -> None:
        entry = self.knowledge.get_model("ollama-qwen3-5-9b", "tr_1")
        self.assertEqual(entry.capabilities.tool_calling, UNKNOWN)
        entry2 = self.knowledge.get_model("ollama-qwen3-5-0-8b", "tr_1")
        self.assertEqual(entry2.capabilities.tool_calling, SUPPORTED)

    def test_measured_metrics(self) -> None:
        entry = self.knowledge.get_model("ollama-qwen3-5-0-8b", "tr_1")
        self.assertEqual(entry.measured_toks_per_s, 30.0)
        entry2 = self.knowledge.get_model("groq-llama-3.1-8b", "tr_1")
        self.assertIsNone(entry2.measured_toks_per_s)
        self.assertEqual(entry2.cost_per_1k_tokens, 0.50)

    def test_list_by_provider(self) -> None:
        ollama = self.knowledge.list_by_provider("ollama", "tr_1")
        self.assertEqual(len(ollama), 2)
        groq = self.knowledge.list_by_provider("groq", "tr_1")
        self.assertEqual(len(groq), 1)


class TestDynamicSwitching(unittest.TestCase):
    """Dynamic model switching with temporary/session/persistent scope."""

    def _make_routing(self):
        from alan.models.routing_intelligence import RoutingIntelligence
        from alan.models.cost_authorization import CostAuthorization

        providers = _make_provider_registry()
        models = _make_model_registry(providers)
        caps = _make_capability_manager(models, providers)
        selection = SelectionManager(providers.all(), models.all())
        cost = CostAuthorization()
        routing = RoutingIntelligence(providers, models, caps, selection, cost)
        return routing, selection

    def test_automatic_mode_by_default(self) -> None:
        routing, _ = self._make_routing()
        decision = routing.resolve_once(
            trace_id="tr_1",
            category=ModelCategory.GENERAL,
            complexity=1,
            local_only=False,
            allow_remote=True,
            max_cost=None,
        )
        self.assertEqual(decision.selection_mode, "automatic")
        self.assertIsNotNone(decision.winner)

    def test_temporary_selection_changes_mode(self) -> None:
        routing, selection = self._make_routing()
        selection.set_temporary("tr_1", "ollama", "qwen3.5:0.8b", "exact_model")
        decision = routing.resolve_once(
            trace_id="tr_1",
            category=ModelCategory.GENERAL,
            complexity=1,
            local_only=False,
            allow_remote=True,
            max_cost=None,
        )
        self.assertEqual(decision.selection_mode, "exact_model")
        self.assertIsNotNone(decision.winner)
        self.assertEqual(decision.winner.provider_id, "ollama")
        self.assertEqual(decision.winner.model_id, "qwen3.5:0.8b")

    def test_clear_selection_returns_to_automatic(self) -> None:
        routing, selection = self._make_routing()
        selection.set_temporary("tr_1", "ollama", "qwen3.5:0.8b", "exact_model")
        decision1 = routing.resolve_once(
            trace_id="tr_1",
            category=ModelCategory.GENERAL,
            complexity=1,
            local_only=False,
            allow_remote=True,
            max_cost=None,
        )
        self.assertEqual(decision1.selection_mode, "exact_model")

        selection.return_to_automatic("tr_1")
        decision2 = routing.resolve_once(
            trace_id="tr_1",
            category=ModelCategory.GENERAL,
            complexity=1,
            local_only=False,
            allow_remote=True,
            max_cost=None,
        )
        self.assertEqual(decision2.selection_mode, "automatic")

    def test_local_only_constraint_excludes_remote(self) -> None:
        routing, selection = self._make_routing()
        selection.set_local_only(True)
        decision = routing.resolve_once(
            trace_id="tr_1",
            category=ModelCategory.GENERAL,
            complexity=1,
            local_only=True,
            allow_remote=True,
            max_cost=None,
        )
        for c in decision.eligible_candidates:
            self.assertEqual(c.provider_profile.provider_locality, "local")

    def test_persistent_selection_affects_routing(self) -> None:
        routing, selection = self._make_routing()
        selection.set_persistent("groq", "llama-3.1-8b-instant", "exact_model")
        decision = routing.resolve_once(
            trace_id="tr_2",
            category=ModelCategory.GENERAL,
            complexity=1,
            local_only=False,
            allow_remote=True,
            max_cost=None,
        )
        self.assertEqual(decision.selection_mode, "exact_model")
        self.assertEqual(decision.winner.provider_id, "groq")
        self.assertEqual(decision.winner.model_id, "llama-3.1-8b-instant")


class _StubRouterProvider:
    """Minimal router provider stub matching ModelProvider interface."""

    def __init__(self, name: str, model: str, local: bool = True, priority: int = 100):
        self.name = name
        self.model = model
        self._local = local
        self._priority = priority
        self._categories = frozenset({ModelCategory.GENERAL})

    @property
    def local(self) -> bool:
        return self._local

    def available(self):
        return True, "ok"

    def supports(self, category):
        return True

    def priority(self):
        return self._priority

    def chat(self, messages, system=None):
        return "stub reply"

    def stream(self, messages, system=None):
        yield "stub reply"

    def describe(self):
        return f"{self.name}:{self.model}"


class TestAuthoritativeMetadata(unittest.TestCase):
    """AgentResult.artifacts reports actual responder metadata."""

    def test_complete_reports_actual_provider(self) -> None:
        router = ModelRouter()
        router.add(_StubRouterProvider("actual-provider", "actual-model", local=True))
        reply, used, meta = router.complete(
            [{"role": "user", "content": "hi"}],
            request=None,
        )
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "actual-provider")
        self.assertEqual(used.model, "actual-model")
        self.assertTrue(used.local)
        self.assertEqual(meta["retry_count"], 0)
        self.assertFalse(meta["fallback"])

    def test_complete_after_failover_reports_fallback_provider(self) -> None:
        router = ModelRouter(max_attempts=2)
        router.add(_StubRouterProvider("broken", "broken-model", local=True, priority=0))
        router.add(_StubRouterProvider("working", "working-model", local=True, priority=10))

        broken = router.providers[0]

        def failing_chat(messages, system=None):
            raise RuntimeError("connection refused")

        broken.chat = failing_chat

        reply, used, meta = router.complete(
            [{"role": "user", "content": "hi"}],
            request=None,
        )
        self.assertEqual(reply, "stub reply")
        self.assertEqual(used.name, "working")
        self.assertEqual(used.model, "working-model")
        self.assertTrue(meta["fallback"])
        # "connection refused" is retryable, so broken provider retries
        # max_attempts (2) times before failing over.
        self.assertEqual(meta["retry_count"], 2)


if __name__ == "__main__":
    unittest.main()
