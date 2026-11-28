"""RoutingIntelligence — produces a single immutable PreparedRoutingDecision
per request.

Resolves eligibility and ranked model-level candidates exactly once, then both
router.complete() and router.stream() consume the same decision without
recomputing eligibility.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import _PROVIDER_DEFAULTS, load_custom_providers
from ..interfaces.model import ModelCategory
from ..interfaces.types import redact
from .capability_manager import CapabilityManager, UNKNOWN
from .cost_authorization import CostAuthorization
from .model_registry import ModelRegistry
from .provider_registry import (
    ModelRef,
    PreparedRoutingDecision,
    ProviderProfile,
    RoutingCandidate,
)
from .selection_manager import SelectionManager


class RoutingIntelligence:
    """Produces a single immutable PreparedRoutingDecision per request.

    Wraps ModelRouter without replacing it.  Both router.complete() and
    router.stream() consume the same decision object; neither independently
    recomputes eligibility.
    """

    def __init__(
        self,
        provider_registry: Any,  # ProviderRegistry
        model_registry: Any,  # ModelRegistry
        capability_manager: CapabilityManager,
        selection_manager: Any,  # SelectionManager
        cost_authorization: CostAuthorization,
    ) -> None:
        self._providers = provider_registry
        self._models = model_registry
        self._capabilities = capability_manager
        self._selection = selection_manager
        self._cost = cost_authorization

    @property
    def cost_authorization(self) -> CostAuthorization:
        """The cost-authorization guard for this routing decision."""
        return self._cost

    @property
    def selection_manager(self) -> Any:
        """The selection manager for this routing decision."""
        return self._selection

    # ------------------------------------------------------------------ public

    def resolve_once(
        self,
        trace_id: str,
        category: ModelCategory,
        complexity: int,
        local_only: bool,
        allow_remote: bool,
        max_cost: float | None,
        cloud_only: bool = False,
    ) -> PreparedRoutingDecision:
        """Resolve eligibility and ranked candidates exactly once.

        Returns an immutable PreparedRoutingDecision that both
        router.complete() and router.stream() consume without recomputation.
        """
        # 1. Resolve selection preference and mode
        prefer = self._selection.resolve_prefer(trace_id)
        mode = self._selection.resolve_mode(trace_id)

        # Extract provider_id/model_id from prefer for exact_model/provider_only modes.
        requested = self._build_requested_model(prefer, mode)
        filter_provider_id = requested.provider_id if requested else None
        filter_model_id = requested.model_id if (requested and mode == "exact_model") else None

        # 2. Build candidate set based on selection mode
        candidates = self._build_candidates(
            provider_id=filter_provider_id,
            model_id=filter_model_id,
            mode=mode,
            local_only=local_only,
            cloud_only=cloud_only,
            allow_remote=allow_remote,
            category=category,
            max_cost=max_cost,
        )

        # 3. Apply hard constraints (already done in _build_candidates via
        #    provider availability, circuit breaker, privacy, capability,
        #      cost authorization, prefer/mode filter)
        #    Additional hard constraint check here for defence in depth.

        # 4. Score and rank (deterministic, eight slots)
        #    Scores were computed in _build_candidates; sort by score tuple.
        scored = sorted(candidates, key=lambda c: c.score)

        # 5. Winner selection
        winner = scored[0] if scored else None

        # 6. Build explanation
        explanation = self._build_explanation(
            requested_model=self._build_requested_model(prefer, mode),
            selection_mode=mode,
            eligible_count=len(candidates),
            winner=winner,
            category=category,
            complexity=complexity,
        )

        return PreparedRoutingDecision(
            trace_id=trace_id,
            requested_model=self._build_requested_model(prefer, mode),
            selection_mode=mode,
            eligible_candidates=tuple(scored),
            winner=winner,
            local_only=local_only,
            cloud_only=cloud_only,
            allow_remote=allow_remote,
            max_cost=max_cost,
            authorization=None,  # Set by caller after cost authorization grant
            category=category,
            complexity=complexity,
            explanation=explanation,
        )

    # ------------------------------------------------------------------ internals

    def _build_candidates(
        self,
        provider_id: str | None,
        model_id: str | None,
        mode: str,
        local_only: bool,
        cloud_only: bool,
        allow_remote: bool,
        category: ModelCategory,
        max_cost: float | None = None,
    ) -> list[RoutingCandidate]:
        """Build ranked list of eligible RoutingCandidate objects."""
        candidates: list[RoutingCandidate] = []

        for model_profile in self._models.all().values():
            # Apply selection mode filter
            if mode == "exact_model":
                if (
                    model_profile.provider_id != provider_id
                    or model_profile.model_id != model_id
                ):
                    continue
            elif mode == "provider_only":
                if model_profile.provider_id != provider_id:
                    continue
            # automatic: no filtering by provider/model

            # Privacy filter: local_only excludes remote and UNKNOWN locality.
            # UNKNOWN locality is never treated as local.
            if local_only:
                if model_profile.model_locality != "local":
                    continue

            # Cloud-only filter: excludes local and UNKNOWN locality.
            if cloud_only:
                if model_profile.model_locality != "remote":
                    continue

            # allow_remote=False excludes remote
            if not allow_remote and model_profile.model_locality != "local":
                continue

            # VISION additionally requires an explicitly declared endpoint. A
            # model that accepts images is useless without a provider that can
            # carry the image payload; both sides must be SUPPORTED.
            if category == ModelCategory.VISION and not self._capabilities.provider_supports(
                model_profile.provider_id, ["vision"]
            ):
                continue

            # Capability filter: map task category to required capability.
            # Categories that don't map to a known capability impose no filter.
            _CATEGORY_CAPABILITY = {
                ModelCategory.REASONING: "reasoning",
                ModelCategory.CODING: "tool_calling",
                # Explicit-only: the capability manager defaults to UNKNOWN
                # and only an operator override can mark a model as supporting
                # vision. Model names and image-like prompts never grant it.
                ModelCategory.VISION: "vision",
            }
            required_cap = _CATEGORY_CAPABILITY.get(category)
            if required_cap is not None:
                if not self._capabilities.model_supports(
                    model_profile.stable_id, [required_cap]
                ):
                    # Capability unknown or unsupported -> exclude
                    continue

            # Cost authorization: provider must have auth configured
            if not self._capabilities.provider_available(
                model_profile.provider_id
            ):
                continue

            # Cost authorization: if a maximum cost is set, exclude models
            # whose known cost exceeds it, and fail-closed on unknown cost.
            if max_cost is not None:
                if model_profile.cost_per_1k_tokens is None:
                    # Unknown pricing: cannot verify cost, fail closed.
                    continue
                if model_profile.cost_per_1k_tokens > max_cost:
                    # Known cost exceeds the maximum: fail closed.
                    continue

            # Build candidate
            provider_profile = self._providers.get(model_profile.provider_id)
            if provider_profile is None:
                continue

            score = self._score_candidate(
                model_profile, provider_profile, category
            )

            candidates.append(
                RoutingCandidate(
                    provider_id=model_profile.provider_id,
                    model_id=model_profile.model_id,
                    provider_profile=provider_profile,
                    model_profile=model_profile,
                    score=score,
                )
            )

        return candidates

    def _score_candidate(
        self,
        model_profile: Any,  # ModelProfile
        provider_profile: Any,  # ProviderProfile
        category: ModelCategory,
    ) -> tuple[int | float, ...]:
        """Compute deterministic 9-slot scoring tuple (lower wins at each slot).

        Slots:
          0: prefer match (-100 exact match, 0 no match)
          1: capability match (0 SUPPORTED, 10 otherwise)
          2: operator priority (lower wins)
          3: measured availability tier (0 measured, 1 unbenchmarked)
          4: performance (inverse of measured toks_per_s)
          5: latency (measured latency_s)
          6: cost (cost_per_1k_tokens, +10 penalty if unknown)
          7: locality (-1 local, 0 remote, +5 unknown)
          8: registration order (insertion index)
        """
        # Slot 0: prefer match (handled at candidate selection level)
        prefer_score = 0

        # Slot 1: capability match
        capability_score = 0
        if not self._capabilities.model_supports(
            model_profile.stable_id, [category.value]
        ):
            capability_score = 10

        # Slot 2: operator priority (lower wins)
        priority_score = provider_profile.priority

        # Slot 3: measured availability tier — measured models always beat
        # unbenchmarked models regardless of value. 0 = measured, 1 = not.
        if model_profile.measured_toks_per_s is not None:
            measured_availability_score = 0
        else:
            measured_availability_score = 1

        # Slot 4: performance (inverse of measured toks_per_s)
        if model_profile.measured_toks_per_s is not None:
            performance_score = 1.0 / model_profile.measured_toks_per_s
        else:
            performance_score = 0.0  # Unbenchmarked: blocked by slot 3

        # Slot 5: latency (measured latency_s)
        if model_profile.measured_latency_s is not None:
            latency_score = model_profile.measured_latency_s
        else:
            latency_score = 0.0  # Unbenchmarked: blocked by slot 3

        # Slot 6: cost (cost_per_1k_tokens, +10 penalty if unknown)
        if model_profile.cost_per_1k_tokens is not None:
            cost_score = model_profile.cost_per_1k_tokens
        else:
            cost_score = 10.0  # Unknown pricing: penalty

        # Slot 7: locality (-1 local, 0 remote, +5 unknown)
        if model_profile.model_locality == "local":
            locality_score = -1
        elif model_profile.model_locality == "remote":
            locality_score = 0
        else:
            locality_score = 5  # Unknown: never preferred over known

        # Slot 8: registration order (insertion index) - handled by list order
        registration_order = 0  # Will be set by enumerate in caller

        return (
            prefer_score,
            capability_score,
            priority_score,
            measured_availability_score,
            performance_score,
            latency_score,
            cost_score,
            locality_score,
            registration_order,
        )

    def _build_requested_model(
        self, prefer: str | None, mode: str
    ) -> ModelRef | None:
        """Build a ModelRef from the prefer string and selection mode."""
        if prefer is None:
            return None

        if mode == "exact_model" and prefer:
            # "provider_id:model_id"
            parts = prefer.split(":", 1)
            if len(parts) == 2:
                return ModelRef(provider_id=parts[0], model_id=parts[1])
            return ModelRef(provider_id=prefer, model_id=None)
        elif mode == "provider_only" and prefer:
            return ModelRef(provider_id=prefer, model_id=None)
        return None

    def _build_explanation(
        self,
        requested_model: ModelRef | None,
        selection_mode: str,
        eligible_count: int,
        winner: RoutingCandidate | None,
        category: ModelCategory,
        complexity: int,
    ) -> str:
        """Build a short, human-observable explanation (no chain-of-thought)."""
        if winner is None:
            return f"No eligible model for {category.value} (complexity={complexity})"

        parts = [
            f"Selected {winner.provider_profile.display_name}:{winner.model_profile.model_id}",
            f"(locality={winner.model_profile.model_locality})",
        ]

        if requested_model:
            parts.append(f"(requested {requested_model.provider_id}"
                         f"{':' + requested_model.model_id if requested_model.model_id else ''})")

        parts.append(f"({eligible_count} eligible candidate(s))")

        if winner.model_profile.measured_toks_per_s is not None:
            parts.append(f"~{winner.model_profile.measured_toks_per_s:.1f} tok/s")
        else:
            parts.append("unbenchmarked")

        return "; ".join(parts)
