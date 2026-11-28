"""Capability manager — tri-state capability separation across provider, model,
and runtime layers.

Capabilities are never inferred from model names. All capabilities default to
``UNKNOWN``. Provider capabilities describe what the endpoint can reach; model
capabilities describe what the model can do; runtime capabilities describe what
ALAN can execute locally (reused from existing ALAN structures).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .provider_registry import ProviderProfile


#: Capability states shared across provider, model, and runtime layers.
SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNKNOWN = "unknown"

CAPABILITY_STATES = frozenset({SUPPORTED, UNSUPPORTED, UNKNOWN})
MODEL_CAPABILITY_NAMES = frozenset(
    {
        "tool_calling",
        "vision",
        "audio",
        "reasoning",
        "streaming",
        "structured_output",
    }
)
PROVIDER_CAPABILITY_NAMES = frozenset(
    {"network_reachable", "auth_configured", "local_process", "vision"}
)


def validate_capability_overrides(raw: object) -> dict[str, dict]:
    """Validate operator capability declarations before they reach routing.

    Invalid states are rejected (``ValueError``) rather than being allowed to
    degrade into SUPPORTED. ``provenance`` is metadata, not a capability.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("capability_overrides must be a mapping")
    validated: dict[str, dict] = {}
    for model_id, override in raw.items():
        if not isinstance(model_id, str) or not model_id:
            raise ValueError("capability override keys must be model ids")
        if not isinstance(override, dict):
            raise ValueError(f"capability override for {model_id} must be a mapping")
        clean: dict[str, Any] = {}
        for name, state in override.items():
            if name == "provenance":
                if state is not None and not isinstance(state, str):
                    raise ValueError(f"invalid provenance for {model_id}")
                continue
            if name not in MODEL_CAPABILITY_NAMES:
                raise ValueError(f"unknown capability {name!r} for {model_id}")
            if state not in CAPABILITY_STATES:
                raise ValueError(
                    f"invalid state {state!r} for {model_id}.{name}"
                )
            clean[name] = state
        if clean:
            validated[model_id] = clean
    return validated


@dataclass(frozen=True)
class CapabilityProvenanceEntry:
    capability: str
    state: str
    source: str


@dataclass(frozen=True)
class ProviderCapability:
    """What a provider/endpoint can reach."""

    network_reachable: str = UNKNOWN
    auth_configured: str = UNKNOWN
    local_process: str = UNKNOWN
    #: Explicit endpoint-level image support. Never inferred from a model name.
    vision: str = UNKNOWN
    provenance: tuple[CapabilityProvenanceEntry, ...] = ()


@dataclass(frozen=True)
class ModelCapability:
    """What a model can do."""

    tool_calling: str = UNKNOWN
    vision: str = UNKNOWN
    audio: str = UNKNOWN
    reasoning: str = UNKNOWN
    streaming: str = UNKNOWN
    structured_output: str = UNKNOWN
    provenance: tuple[CapabilityProvenanceEntry, ...] = ()


@dataclass(frozen=True)
class RuntimeCapability:
    """What ALAN can execute locally (reuses existing ALAN structures)."""

    execution: str = UNKNOWN
    browser: str = UNKNOWN
    coding: str = UNKNOWN


class CapabilityManager:
    """Manages tri-state capabilities with operator overrides.

    Applies operator overrides from ``ami_state.json`` capability_overrides.
    A model is usable only when provider capability (available/auth) AND
    required model capability are both satisfied.
    """

    def __init__(
        self,
        provider_profiles: dict[str, ProviderProfile],
        model_profiles: dict[str, ModelProfile],
        capability_overrides: dict[str, dict] | None = None,
    ) -> None:
        self._provider_profiles = provider_profiles
        # Copy: applying overrides must never mutate a registry's own mapping.
        self._model_profiles = dict(model_profiles)
        self._overrides = validate_capability_overrides(capability_overrides)
        self._apply_overrides()

    def _apply_overrides(self) -> None:
        """Apply operator-declared capability overrides to model profiles."""
        # Overrides are applied at construction; they are stored in ami_state.json
        # and re-applied on reload. The override dict maps model stable_id ->
        # {capability: state, provenance: source}.
        for model_id, override in self._overrides.items():
            model = self._model_profiles.get(model_id)
            if model is None:
                continue
            # Deferred import to avoid circular dependency with model_registry
            from .model_registry import ModelProfile
            caps = {}
            provenance_entries: list[CapabilityProvenanceEntry] = []
            for cap_name in (
                "tool_calling",
                "vision",
                "audio",
                "reasoning",
                "streaming",
                "structured_output",
            ):
                if cap_name in override:
                    caps[cap_name] = override[cap_name]
                    provenance_entries.append(
                        CapabilityProvenanceEntry(
                            capability=cap_name,
                            state=override[cap_name],
                            source="operator_override",
                        )
                    )
            if caps:
                new_caps = ModelCapability(
                    tool_calling=caps.get("tool_calling", model.capabilities.tool_calling),
                    vision=caps.get("vision", model.capabilities.vision),
                    audio=caps.get("audio", model.capabilities.audio),
                    reasoning=caps.get("reasoning", model.capabilities.reasoning),
                    streaming=caps.get("streaming", model.capabilities.streaming),
                    structured_output=caps.get(
                        "structured_output", model.capabilities.structured_output
                    ),
                    provenance=tuple(provenance_entries),
                )
                self._model_profiles[model_id] = ModelProfile(
                    stable_id=model.stable_id,
                    display_name=model.display_name,
                    provider_id=model.provider_id,
                    model_id=model.model_id,
                    family=model.family,
                    model_locality=model.model_locality,
                    context_limit=model.context_limit,
                    output_limit=model.output_limit,
                    capabilities=new_caps,
                    suitability=model.suitability,
                    measured_toks_per_s=model.measured_toks_per_s,
                    measured_ttft_s=model.measured_ttft_s,
                    measured_load_time_s=model.measured_load_time_s,
                    measured_latency_s=model.measured_latency_s,
                    cost_per_1k_tokens=model.cost_per_1k_tokens,
                    last_success=model.last_success,
                    status=model.status,
                    discovery_source=model.discovery_source,
                )

    # ------------------------------------------------------------------ queries

    def provider_capability(
        self, provider_id: str, capability: str
    ) -> str:
        """Return the capability state for a provider."""
        profile = self._provider_profiles.get(provider_id)
        if profile is None:
            return UNKNOWN
        caps = profile.capabilities
        mapping = {
            "network_reachable": caps.network_reachable,
            "auth_configured": caps.auth_configured,
            "local_process": caps.local_process,
            "vision": caps.vision,
        }
        return mapping.get(capability, UNKNOWN)

    def provider_supports(
        self, provider_id: str, required: list[str]
    ) -> bool:
        """Return True only when every required provider capability is SUPPORTED."""
        return all(
            self.provider_capability(provider_id, cap) == SUPPORTED
            for cap in required
        )

    def model_capability(
        self, model_stable_id: str, capability: str
    ) -> str:
        """Return the capability state for a model."""
        profile = self._model_profiles.get(model_stable_id)
        if profile is None:
            return UNKNOWN
        caps = profile.capabilities
        mapping = {
            "tool_calling": caps.tool_calling,
            "vision": caps.vision,
            "audio": caps.audio,
            "reasoning": caps.reasoning,
            "streaming": caps.streaming,
            "structured_output": caps.structured_output,
        }
        return mapping.get(capability, UNKNOWN)

    def model_supports(
        self, model_stable_id: str, required: list[str]
    ) -> bool:
        """Return True if the model supports all required capabilities.

        UNKNOWN is never treated as SUPPORTED.
        """
        for cap in required:
            if self.model_capability(model_stable_id, cap) != SUPPORTED:
                return False
        return True

    def provider_available(self, provider_id: str) -> bool:
        """Return True if the provider is available (auth configured).

        Network reachability is a runtime health check, not a routing
        constraint -- it is checked at call time, not at selection time.
        """
        profile = self._provider_profiles.get(provider_id)
        if profile is None:
            return False
        return self.provider_capability(provider_id, "auth_configured") == SUPPORTED

    def model_is_usable(
        self,
        model_stable_id: str,
        required_capabilities: list[str] | None = None,
        require_provider_available: bool = True,
    ) -> bool:
        """Return True if the model is usable for the given required capabilities.

        A model is usable only when provider capability (available/auth) AND
        required model capability are both satisfied. Unknown optional
        capabilities do not block ordinary text generation.
        """
        profile = self._model_profiles.get(model_stable_id)
        if profile is None:
            return False

        # Provider must be available if required.
        if require_provider_available:
            provider_profile = self._provider_profiles.get(profile.provider_id)
            if provider_profile is None:
                return False
            if (
                self.provider_capability(profile.provider_id, "auth_configured")
                != SUPPORTED
            ):
                return False

        # Required model capabilities must be SUPPORTED (not UNKNOWN/UNSUPPORTED).
        if required_capabilities:
            for cap in required_capabilities:
                if self.model_capability(model_stable_id, cap) != SUPPORTED:
                    return False

        return True
