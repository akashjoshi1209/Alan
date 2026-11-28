"""ModelKnowledge — answers model questions from actual registry/live metadata.

Distinguishes five model categories:

* **configured** — present in settings.toml / custom_providers.json
* **installed local** — discovered via Ollama (or other local runtime) catalogue
* **catalogued cloud** — known cloud model IDs from provider catalogues
* **verified inference-capable** — confirmed able to answer (last_success is not None)
* **currently selected** — the active temporary/session/persistent selection

Capabilities are read from the registry; never inferred from model names.
Unknown capabilities remain UNKNOWN.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..interfaces.model import ModelCategory
from .capability_manager import UNKNOWN, CapabilityManager
from .model_registry import ModelRegistry
from .provider_registry import ProviderRegistry
from .selection_manager import SelectionManager


@dataclass(frozen=True)
class ModelKnowledgeEntry:
    """Snapshot of what is known about one model."""

    stable_id: str
    provider_id: str
    model_id: str
    display_name: str
    provider_locality: str  # "local" | "remote" | "unknown"
    is_configured: bool
    is_installed_local: bool
    is_catalogued_cloud: bool
    is_verified: bool  # last_success is not None
    is_currently_selected: bool
    capabilities: Any  # ModelCapability
    suitability: tuple  # tuple of SuitabilityEntry
    measured_toks_per_s: float | None
    measured_ttft_s: float | None
    measured_latency_s: float | None
    cost_per_1k_tokens: float | None
    status: str
    discovery_source: str | None


class ModelKnowledge:
    """Read-only model knowledge projected from registry/live metadata.

    Never reads credential values. All answers come from the registry or live
    metadata — never from model-generated JSON or model-name inference.
    """

    def __init__(
        self,
        provider_registry: ProviderRegistry,
        model_registry: ModelRegistry,
        capability_manager: CapabilityManager,
        selection_manager: SelectionManager,
    ) -> None:
        self._providers = provider_registry
        self._models = model_registry
        self._capabilities = capability_manager
        self._selection = selection_manager

    # ------------------------------------------------------------------ queries

    def all_models(self, trace_id: str) -> list[ModelKnowledgeEntry]:
        """Return knowledge entries for every known model, sorted by stable_id."""
        entries: list[ModelKnowledgeEntry] = []
        for profile in self._models.all().values():
            entries.append(self._entry_for(profile, trace_id))
        entries.sort(key=lambda e: e.stable_id)
        return entries

    def get_model(self, stable_id: str, trace_id: str) -> ModelKnowledgeEntry | None:
        """Return knowledge for one model by stable_id, or None."""
        profile = self._models.get(stable_id)
        if profile is None:
            return None
        return self._entry_for(profile, trace_id)

    def get_model_by_ref(
        self, provider_id: str, model_id: str, trace_id: str
    ) -> ModelKnowledgeEntry | None:
        """Return knowledge for one model by (provider_id, model_id)."""
        for profile in self._models.all().values():
            if profile.provider_id == provider_id and profile.model_id == model_id:
                return self._entry_for(profile, trace_id)
        return None

    def list_by_provider(self, provider_id: str, trace_id: str) -> list[ModelKnowledgeEntry]:
        """Return knowledge entries for all models of one provider."""
        entries: list[ModelKnowledgeEntry] = []
        for profile in self._models.by_provider(provider_id):
            entries.append(self._entry_for(profile, trace_id))
        entries.sort(key=lambda e: e.model_id)
        return entries

    def list_local(self, trace_id: str) -> list[ModelKnowledgeEntry]:
        """Return knowledge entries for all local models."""
        return [
            e
            for e in self.all_models(trace_id)
            if e.provider_locality == "local"
        ]

    def list_cloud(self, trace_id: str) -> list[ModelKnowledgeEntry]:
        """Return knowledge entries for all remote models."""
        return [
            e
            for e in self.all_models(trace_id)
            if e.provider_locality == "remote"
        ]

    def list_verified(self, trace_id: str) -> list[ModelKnowledgeEntry]:
        """Return knowledge entries for verified (inference-capable) models."""
        return [e for e in self.all_models(trace_id) if e.is_verified]

    def list_unverified(self, trace_id: str) -> list[ModelKnowledgeEntry]:
        """Return knowledge entries for unverified models."""
        return [e for e in self.all_models(trace_id) if not e.is_verified]

    def current_selection(self, trace_id: str) -> ModelKnowledgeEntry | None:
        """Return knowledge for the currently selected model, if any."""
        selection = self._selection.active_selection(trace_id)
        if selection is None:
            return None
        return self.get_model_by_ref(
            selection.provider_id, selection.model_id or "", trace_id
        )

    # ------------------------------------------------------------------ comparisons

    def compare(
        self,
        provider_id1: str,
        model_id1: str,
        provider_id2: str,
        model_id2: str,
        trace_id: str,
    ) -> tuple[ModelKnowledgeEntry | None, ModelKnowledgeEntry | None]:
        """Return knowledge entries for two models, side by side."""
        e1 = self.get_model_by_ref(provider_id1, model_id1, trace_id)
        e2 = self.get_model_by_ref(provider_id2, model_id2, trace_id)
        return e1, e2

    # ------------------------------------------------------------------ internals

    def _entry_for(
        self, profile: Any, trace_id: str  # ModelProfile
    ) -> ModelKnowledgeEntry:
        provider_profile = self._providers.get(profile.provider_id)
        provider_locality = (
            provider_profile.provider_locality if provider_profile else "unknown"
        )

        # Determine configured / installed local / catalogued cloud from
        # discovery_source and locality — never inferred from the model name.
        discovery_source = profile.discovery_source or ""
        is_configured = discovery_source in ("settings", "custom")
        is_installed_local = provider_locality == "local"
        is_catalogued_cloud = provider_locality == "remote"

        is_verified = profile.status == "verified" or profile.last_success is not None
        is_currently_selected = self._is_selected(profile, trace_id)

        capabilities = profile.capabilities

        return ModelKnowledgeEntry(
            stable_id=profile.stable_id,
            provider_id=profile.provider_id,
            model_id=profile.model_id,
            display_name=profile.display_name,
            provider_locality=provider_locality,
            is_configured=is_configured,
            is_installed_local=is_installed_local,
            is_catalogued_cloud=is_catalogued_cloud,
            is_verified=is_verified,
            is_currently_selected=is_currently_selected,
            capabilities=capabilities,
            suitability=profile.suitability,
            measured_toks_per_s=profile.measured_toks_per_s,
            measured_ttft_s=profile.measured_ttft_s,
            measured_latency_s=profile.measured_latency_s,
            cost_per_1k_tokens=profile.cost_per_1k_tokens,
            status=profile.status,
            discovery_source=discovery_source,
        )

    def _is_selected(self, profile: Any, trace_id: str) -> bool:
        """Return True if this profile matches the active selection."""
        selection = self._selection.active_selection(trace_id)
        if selection is None:
            return False
        if selection.model_id is None:
            # provider_only selection matches any model of that provider
            return profile.provider_id == selection.provider_id
        return (
            profile.provider_id == selection.provider_id
            and profile.model_id == selection.model_id
        )

    def update_model_performance(
        self,
        stable_id: str,
        *,
        measured_latency_s: float | None = None,
        measured_toks_per_s: float | None = None,
        measured_ttft_s: float | None = None,
        measured_load_time_s: float | None = None,
    ) -> None:
        """Update a model's measured performance metrics (moving averages).

        Delegates to the underlying ModelRegistry. Only the provided fields
        are updated; others are preserved.
        """
        self._models.update_performance(
            stable_id,
            measured_latency_s=measured_latency_s,
            measured_toks_per_s=measured_toks_per_s,
            measured_ttft_s=measured_ttft_s,
            measured_load_time_s=measured_load_time_s,
        )
