"""Focused regression tests for paid-inference authorization in the orchestrator.

The approval path must work with the immutable ``PreparedRoutingDecision``:
approval is granted and evaluated through the shared ``CostAuthorization``, and
execution proceeds to the router without mutating the frozen routing decision.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

from alan.core.events import EventBus
from alan.core.orchestrator import Orchestrator, OrchestratorConfig
from alan.interfaces.model import ModelCategory, ModelProvider
from alan.interfaces.types import RiskLevel
from alan.models.capability_manager import ModelCapability, ProviderCapability
from alan.models.cost_authorization import CostAuthorization
from alan.models.model_registry import ModelProfile
from alan.models.provider_registry import (
    PreparedRoutingDecision,
    ProviderProfile,
    RoutingCandidate,
)
from alan.models.router import ModelRouter
from alan.permissions.gate import default_gate
from alan.tools.registry import ToolRegistry


class _RecordingCostAuthorization(CostAuthorization):
    """Cost guard that records the evaluation and router revalidation points."""

    def __init__(self, max_cost_per_request: float | None) -> None:
        super().__init__(max_cost_per_request=max_cost_per_request)
        self.grant_calls: list[object] = []
        self.evaluate_calls: list[dict] = []
        self.revalidate_grants: list[object] = []

    def grant_authorization(self, trace_id, max_cost, ttl_seconds=300.0):
        grant = super().grant_authorization(trace_id, max_cost, ttl_seconds)
        self.grant_calls.append(grant)
        return grant

    def evaluate(self, *args, **kwargs):
        grant = super().evaluate(*args, **kwargs)
        self.evaluate_calls.append({"args": args, "kwargs": kwargs, "grant": grant})
        return grant

    def revalidate(self, trace_id, max_cost=None):
        self.revalidate_grants.append(self.current_grant())
        return super().revalidate(trace_id, max_cost)


class _StubRemoteProvider(ModelProvider):
    """A paid provider that records whether the router reached it."""

    name = "paid-provider"
    model = "paid-model"
    categories = frozenset({ModelCategory.GENERAL})

    def __init__(self) -> None:
        self.calls = 0

    @property
    def local(self) -> bool:
        return False

    def chat(self, messages, system=None):
        self.calls += 1
        return "paid reply"


class _StubSelectionManager:
    """No operator selection: the fake routing decision chooses the winner."""

    def get_cloud_only(self) -> bool:
        return False

    def get_local_only(self) -> bool:
        return False


def _make_paid_decision(
    trace_id: str, max_cost: float | None, price_per_1k: float
) -> PreparedRoutingDecision:
    """Build the real frozen decision type with a remote (paid) winner."""
    provider_profile = ProviderProfile(
        stable_id="paid-provider",
        display_name="Paid Provider",
        provider_type="openai_compatible",
        credential_env_name="PAID_API_KEY",
        endpoint_ref=None,
        provider_locality="remote",
        priority=50,
        categories=(ModelCategory.GENERAL,),
        capabilities=ProviderCapability(),
        status="configured",
        last_check=None,
        health_result=None,
    )
    model_profile = ModelProfile(
        stable_id="paid-provider:paid-model",
        display_name="Paid Model",
        provider_id="paid-provider",
        model_id="paid-model",
        family="test",
        model_locality="remote",
        context_limit=1000,
        output_limit=100,
        capabilities=ModelCapability(),
        suitability=(),
        measured_toks_per_s=None,
        measured_ttft_s=None,
        measured_load_time_s=None,
        measured_latency_s=None,
        cost_per_1k_tokens=price_per_1k,
        last_success=None,
        status="configured",
        discovery_source="test",
    )
    winner = RoutingCandidate(
        provider_id="paid-provider",
        model_id="paid-model",
        provider_profile=provider_profile,
        model_profile=model_profile,
        score=(0, 0, 0, 1),
    )
    return PreparedRoutingDecision(
        trace_id=trace_id,
        requested_model=None,
        selection_mode="automatic",
        eligible_candidates=(winner,),
        winner=winner,
        local_only=False,
        cloud_only=False,
        allow_remote=True,
        max_cost=max_cost,
        authorization=None,
        category=ModelCategory.GENERAL,
        complexity=1,
        explanation="test paid winner",
    )


class _StubRoutingIntelligence:
    """Minimal RoutingIntelligence surface used by Orchestrator.run."""

    def __init__(
        self, cost_authorization: _RecordingCostAuthorization, price_per_1k: float
    ) -> None:
        self.cost_authorization = cost_authorization
        self.selection_manager = _StubSelectionManager()
        self.price_per_1k = price_per_1k
        self.decisions: list[PreparedRoutingDecision] = []

    def resolve_once(self, **kwargs):
        decision = _make_paid_decision(
            kwargs["trace_id"], kwargs["max_cost"], self.price_per_1k
        )
        self.decisions.append(decision)
        return decision


def _build_harness(
    *, approved: bool, max_cost: float | None = 1.0, price_per_1k: float = 0.5
):
    cost = _RecordingCostAuthorization(max_cost)
    router = ModelRouter(cost_authorization=cost)
    provider = _StubRemoteProvider()
    router.add(provider)
    routing = _StubRoutingIntelligence(cost, price_per_1k)
    bus = EventBus()
    registry = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=bus)

    approvals = []

    def confirmer(request):
        approvals.append(request)
        return approved

    orchestrator = Orchestrator(
        router,
        registry,
        bus=bus,
        routing=routing,
        config=OrchestratorConfig(
            auto_recall=False,
            auto_remember=False,
            local_only=False,
            confirmer=confirmer,
        ),
    )
    return SimpleNamespace(
        orchestrator=orchestrator,
        cost=cost,
        router=router,
        provider=provider,
        routing=routing,
        approvals=approvals,
    )


def test_paid_inference_approval_completes_without_mutating_frozen_decision():
    harness = _build_harness(approved=True)

    result = harness.orchestrator.run(
        "hello",
        session_id="paid-session",
        trace_id="trace-paid-approved",
        remember=False,
        allowed_tools=frozenset(),
    )

    assert result.success is True
    assert result.output == "paid reply"
    assert harness.provider.calls == 1

    assert len(harness.approvals) == 1
    request = harness.approvals[0]
    assert request.capability == "paid_inference"
    assert request.risk == RiskLevel.MEDIUM_RISK
    assert request.trace_id == "trace-paid-approved"

    assert len(harness.cost.grant_calls) == 1
    assert harness.cost.grant_calls[0].trace_id == "trace-paid-approved"

    assert len(harness.cost.evaluate_calls) == 1
    evaluation = harness.cost.evaluate_calls[0]
    assert evaluation["kwargs"]["is_paid_model"] is True
    assert evaluation["grant"] is not None
    assert evaluation["grant"].trace_id == "trace-paid-approved"

    # The router must still revalidate against the same grant before invoking
    # the paid provider.
    assert any(
        grant is not None and grant.trace_id == "trace-paid-approved"
        for grant in harness.cost.revalidate_grants
    )

    decision = harness.routing.decisions[0]
    assert decision.authorization is None
    try:
        decision.authorization = evaluation["grant"]
    except FrozenInstanceError:
        pass
    else:  # pragma: no cover - only reached if the dataclass stops being frozen
        raise AssertionError("PreparedRoutingDecision is no longer frozen")


def test_paid_inference_rejected_approval_stops_before_router():
    harness = _build_harness(approved=False)

    result = harness.orchestrator.run(
        "hello",
        session_id="paid-session",
        trace_id="trace-paid-rejected",
        remember=False,
        allowed_tools=frozenset(),
    )

    assert result.success is False
    assert "no authorization granted" in (result.error or "")
    assert len(harness.approvals) == 1
    assert harness.cost.grant_calls == []
    assert harness.provider.calls == 0


def test_paid_inference_cost_limit_denial_stops_before_router():
    # 0.5/1k for 1000 prompt + 100 output tokens gives a 0.55 bound, which
    # exceeds the 0.10 configured maximum.
    harness = _build_harness(approved=True, max_cost=0.10)

    result = harness.orchestrator.run(
        "hello",
        session_id="paid-session",
        trace_id="trace-paid-over-budget",
        remember=False,
        allowed_tools=frozenset(),
    )

    assert result.success is False
    assert "cost authorization denied" in (result.error or "")
    assert len(harness.cost.grant_calls) == 1
    assert len(harness.cost.evaluate_calls) == 1
    assert harness.cost.evaluate_calls[0]["grant"] is None
    assert harness.provider.calls == 0
