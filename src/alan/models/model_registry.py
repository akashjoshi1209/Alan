"""Model registry — projection over configured models and discovered catalogue.

Builds ``ModelProfile`` objects from ``settings.toml`` provider tables,
``custom_providers.json`` entries, and discovered catalogue entries (Ollama
``/api/tags``, provider catalogues when reachable). Never infers capabilities
from model names: all capabilities default to ``UNKNOWN``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..config import (
    load_custom_providers,
    normalize_model_capabilities,
    provider_declarations,
)
from ..interfaces.model import ModelCategory
from .capability_manager import (
    CapabilityProvenanceEntry,
    ModelCapability,
    SUPPORTED,
    UNSUPPORTED,
    UNKNOWN,
)
from .provider_registry import ProviderProfile


@dataclass(frozen=True)
class SuitabilityEntry:
    task: str
    rating: str


@dataclass(frozen=True)
class ModelProfile:
    """Deeply immutable snapshot of one model."""

    stable_id: str
    display_name: str
    provider_id: str
    model_id: str
    family: str | None
    model_locality: str
    context_limit: int | None
    output_limit: int | None
    capabilities: ModelCapability
    suitability: tuple[SuitabilityEntry, ...]
    measured_toks_per_s: float | None
    measured_ttft_s: float | None
    measured_load_time_s: float | None
    measured_latency_s: float | None
    cost_per_1k_tokens: float | None
    last_success: datetime | None
    status: str
    discovery_source: str | None


#: Map provider name -> list of model IDs configured for that provider.
#: Built from settings.toml provider tables and custom_providers.json entries.


def _configured_models(
    settings: Any | None = None,
    custom_providers: list[dict] | None = None,
) -> dict[str, list[tuple[str, tuple[str, ...]]]]:
    """Return provider_id -> [(model_id, explicit capabilities)] declarations.

    Both built-in and custom providers are projected from the same normalized
    config data the provider registry uses. Capabilities come only from explicit
    ``model_capabilities`` declarations, never from model names.
    """
    models: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
    declarations: list[dict] = list(provider_declarations(settings).values())
    if custom_providers is None:
        custom_providers = load_custom_providers()
    for cp in custom_providers:
        if isinstance(cp, dict) and cp.get("name"):
            declarations.append(cp)

    for declaration in declarations:
        name = declaration.get("name")
        model = declaration.get("model")
        if not name or not model:
            continue
        declared = normalize_model_capabilities(
            declaration.get("model_capabilities", {})
        )
        # Exact match only: a declaration for one model id must never grant a
        # capability to a sibling model with a similar name.
        capabilities = declared.get(model, ())
        models.setdefault(name, []).append((model, capabilities))
    return models


class ModelRegistry:
    """In-memory projection over configured models and discovered catalogue.

    Constructed at runtime from existing configuration. Never infers
    capabilities from model names — all capabilities default to UNKNOWN.
    Separates discovered catalogue entries from configured, verified,
    unavailable, and currently usable models.
    """

    def __init__(
        self,
        provider_profiles: dict[str, ProviderProfile],
        settings: Any | None = None,
        custom_providers: list[dict] | None = None,
    ) -> None:
        self._models: dict[str, ModelProfile] = {}
        self._provider_profiles = provider_profiles
        self._settings = settings
        self._custom_providers = custom_providers
        self._build()

    def _build(self) -> None:
        models: dict[str, ModelProfile] = {}
        configured = _configured_models(self._settings, self._custom_providers)

        for provider_id, declarations in configured.items():
            provider_profile = self._provider_profiles.get(provider_id)
            provider_locality = (
                provider_profile.provider_locality if provider_profile else "unknown"
            )
            for model_id, declared_capabilities in declarations:
                stable_id = f"{provider_id}-{model_id.replace('/', '-').replace(':', '-')}"
                capability_values = {
                    "tool_calling": UNKNOWN,
                    "vision": UNKNOWN,
                    "audio": UNKNOWN,
                    "reasoning": UNKNOWN,
                    "streaming": UNKNOWN,
                    "structured_output": UNKNOWN,
                }
                for capability in declared_capabilities:
                    if capability in capability_values:
                        capability_values[capability] = SUPPORTED
                provenance = tuple(
                    CapabilityProvenanceEntry(
                        capability=capability,
                        state=SUPPORTED,
                        source="config",
                    )
                    for capability in declared_capabilities
                    if capability in capability_values
                )
                models[stable_id] = ModelProfile(
                    stable_id=stable_id,
                    display_name=model_id.split("/")[-1] if "/" in model_id else model_id,
                    provider_id=provider_id,
                    model_id=model_id,
                    family=None,
                    model_locality=provider_locality,
                    context_limit=None,
                    output_limit=None,
                    capabilities=ModelCapability(
                        **capability_values,
                        provenance=provenance,
                    ),
                    suitability=(),
                    measured_toks_per_s=None,
                    measured_ttft_s=None,
                    measured_load_time_s=None,
                    measured_latency_s=None,
                    cost_per_1k_tokens=None,
                    last_success=None,
                    status="configured",
                    discovery_source="settings",
                )

        self._models = models

    def all(self) -> dict[str, ModelProfile]:
        """Return all model profiles (immutable copy)."""
        return dict(self._models)

    def get(self, stable_id: str) -> ModelProfile | None:
        """Return one model profile by stable ID, or None."""
        return self._models.get(stable_id)

    def by_provider(self, provider_id: str) -> tuple[ModelProfile, ...]:
        """Return all model profiles for a given provider."""
        return tuple(
            m for m in self._models.values() if m.provider_id == provider_id
        )

    def by_status(self, status: str) -> tuple[ModelProfile, ...]:
        """Return all model profiles with a given status."""
        return tuple(m for m in self._models.values() if m.status == status)

    def update_status(self, stable_id: str, status: str) -> None:
        """Update a model's status (runtime verification result)."""
        current = self._models.get(stable_id)
        if current is None:
            return
        self._models[stable_id] = ModelProfile(
            stable_id=current.stable_id,
            display_name=current.display_name,
            provider_id=current.provider_id,
            model_id=current.model_id,
            family=current.family,
            model_locality=current.model_locality,
            context_limit=current.context_limit,
            output_limit=current.output_limit,
            capabilities=current.capabilities,
            suitability=current.suitability,
            measured_toks_per_s=current.measured_toks_per_s,
            measured_ttft_s=current.measured_ttft_s,
            measured_load_time_s=current.measured_load_time_s,
            measured_latency_s=current.measured_latency_s,
            cost_per_1k_tokens=current.cost_per_1k_tokens,
            last_success=current.last_success,
            status=status,
            discovery_source=current.discovery_source,
        )

    def update_performance(
        self,
        stable_id: str,
        *,
        measured_latency_s: float | None = None,
        measured_toks_per_s: float | None = None,
        measured_ttft_s: float | None = None,
        measured_load_time_s: float | None = None,
    ) -> None:
        """Update a model's measured performance metrics (moving averages).

        Only the provided fields are updated; others are preserved from the
        current profile.
        """
        current = self._models.get(stable_id)
        if current is None:
            return
        self._models[stable_id] = ModelProfile(
            stable_id=current.stable_id,
            display_name=current.display_name,
            provider_id=current.provider_id,
            model_id=current.model_id,
            family=current.family,
            model_locality=current.model_locality,
            context_limit=current.context_limit,
            output_limit=current.output_limit,
            capabilities=current.capabilities,
            suitability=current.suitability,
            measured_toks_per_s=(
                measured_toks_per_s
                if measured_toks_per_s is not None
                else current.measured_toks_per_s
            ),
            measured_ttft_s=(
                measured_ttft_s
                if measured_ttft_s is not None
                else current.measured_ttft_s
            ),
            measured_load_time_s=(
                measured_load_time_s
                if measured_load_time_s is not None
                else current.measured_load_time_s
            ),
            measured_latency_s=(
                measured_latency_s
                if measured_latency_s is not None
                else current.measured_latency_s
            ),
            cost_per_1k_tokens=current.cost_per_1k_tokens,
            last_success=current.last_success,
            status=current.status,
            discovery_source=current.discovery_source,
        )

    def mark_verified(self, stable_id: str) -> None:
        """Mark a model as verified (inference succeeded)."""
        current = self._models.get(stable_id)
        if current is None:
            return
        self._models[stable_id] = ModelProfile(
            stable_id=current.stable_id,
            display_name=current.display_name,
            provider_id=current.provider_id,
            model_id=current.model_id,
            family=current.family,
            model_locality=current.model_locality,
            context_limit=current.context_limit,
            output_limit=current.output_limit,
            capabilities=current.capabilities,
            suitability=current.suitability,
            measured_toks_per_s=current.measured_toks_per_s,
            measured_ttft_s=current.measured_ttft_s,
            measured_load_time_s=current.measured_load_time_s,
            measured_latency_s=current.measured_latency_s,
            cost_per_1k_tokens=current.cost_per_1k_tokens,
            last_success=datetime.now(),
            status="verified",
            discovery_source=current.discovery_source,
        )
