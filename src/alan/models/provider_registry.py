"""Provider registry — projection over Alan's existing provider configuration.

Reads from ``config.PROVIDER_NAMES``, ``config.API_KEY_ENV``,
``config._PROVIDER_DEFAULTS``, ``config.load_custom_providers()``, and
``runtime.build_router()`` candidates. Never reads credential *values* — only
env-var names. Never an independent source of truth: rebuilt from existing
config on every construction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, TYPE_CHECKING
import os

from ..config import (
    API_KEY_ENV,
    PROVIDER_NAMES,
    _PROVIDER_DEFAULTS,
    load_custom_providers,
    normalize_categories,
    provider_declarations,
)
from ..interfaces.model import ModelCategory
from .capability_manager import (
    CapabilityProvenanceEntry,
    ModelCapability,
    ProviderCapability,
    SUPPORTED,
    UNSUPPORTED,
    UNKNOWN,
)
from .cost_authorization import AuthorizationGrant

if TYPE_CHECKING:
    from .model_registry import ModelProfile


@dataclass(frozen=True)
class ProviderProfile:
    """Deeply immutable snapshot of one provider."""

    stable_id: str
    display_name: str
    provider_type: str
    credential_env_name: str | None
    endpoint_ref: str | None
    provider_locality: str
    priority: int
    categories: tuple[ModelCategory, ...]
    capabilities: ProviderCapability
    status: str
    last_check: datetime | None
    health_result: str | None


#: Display names for built-in providers.
_BUILTIN_DISPLAY_NAMES = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "ollama": "Ollama (local)",
    "ollama-vision": "Ollama Vision (local)",
    "ollama-door-vision": "Ollama Door Vision (local)",
}

#: Provider types.
_BUILTIN_PROVIDER_TYPES = {
    "openai": "openai_compatible",
    "anthropic": "anthropic",
    "groq": "openai_compatible",
    "openrouter": "openai_compatible",
    "ollama": "ollama",
    "ollama-vision": "ollama",
    "ollama-door-vision": "ollama",
}

#: Default locality for built-in providers.
_BUILTIN_LOCALITY: dict[str, str] = {
    "openai": "remote",
    "anthropic": "remote",
    "groq": "remote",
    "openrouter": "remote",
    "ollama": "local",
    "ollama-vision": "local",
    "ollama-door-vision": "local",
}


class ProviderRegistry:
    """In-memory projection over existing provider configuration.

    Constructed from ``config.py`` and ``custom_providers.json`` at runtime.
    Never reads credential values — only env-var names. Rebuilt on
    ``reload_router()`` or settings change; never an independent source of truth.
    """

    def __init__(
        self,
        custom_providers: list[dict] | None = None,
        settings: Any | None = None,
    ) -> None:
        self._providers: dict[str, ProviderProfile] = {}
        self._build(custom_providers, settings)

    # ------------------------------------------------------------------ build

    def _build(
        self, custom_providers: list[dict] | None, settings: Any | None = None
    ) -> None:
        providers: dict[str, ProviderProfile] = {}
        declarations = provider_declarations(settings)

        # Built-in providers from the same normalized declarations the model
        # registry uses, so provider and model capability claims cannot drift.
        for name in PROVIDER_NAMES:
            if settings is None and name in ("ollama-vision", "ollama-door-vision"):
                # No configuration was supplied, so there is no explicit VLM
                # declaration to project. Keep the default registry capability
                # baseline unknown rather than silently granting vision.
                continue
            defaults = declarations.get(name, _PROVIDER_DEFAULTS.get(name, {}))
            env_name = API_KEY_ENV.get(name)
            priority = int(defaults.get("priority", 100))
            categories = tuple(
                ModelCategory(c)
                for c in normalize_categories(defaults.get("categories", ()))
            )
            locality = _BUILTIN_LOCALITY.get(name, "unknown")
            providers[name] = ProviderProfile(
                stable_id=name,
                display_name=_BUILTIN_DISPLAY_NAMES.get(name, name),
                provider_type=_BUILTIN_PROVIDER_TYPES.get(name, "openai_compatible"),
                credential_env_name=env_name,
                endpoint_ref=str(defaults.get("base_url", "")) or None,
                provider_locality=locality,
                priority=priority,
                categories=categories,
                capabilities=ProviderCapability(
                    network_reachable="unknown",
                    #: A provider that requires no credentials (no env-var name,
                    #: e.g. a local Ollama provider) is always authenticated.
                    #: Providers that require credentials are supported only
                    #: when their env var is present in the environment; the
                    #: actual key value is verified at call time by the
                    #: provider itself -- this module checks presence only, never
                    #: reads the secret value.
                    auth_configured=(
                        "supported"
                        if not env_name or os.environ.get(env_name, "").strip()
                        else "unsupported"
                    ),
                    local_process=SUPPORTED if locality == "local" else UNKNOWN,
                    vision=(
                        SUPPORTED if ModelCategory.VISION in categories else UNKNOWN
                    ),
                    provenance=(
                        CapabilityProvenanceEntry(
                            capability="auth_configured",
                            state=(
                                "supported"
                                if not env_name or os.environ.get(env_name, "").strip()
                                else "unsupported"
                            ),
                            source="config",
                        ),
                        *(
                            (
                                CapabilityProvenanceEntry(
                                    capability="vision",
                                    state=SUPPORTED,
                                    source="config",
                                ),
                            )
                            if ModelCategory.VISION in categories
                            else ()
                        ),
                    ),
                ),
                status="configured",
                last_check=None,
                health_result=None,
            )

        # Custom providers from custom_providers.json.
        custom = custom_providers if custom_providers is not None else load_custom_providers()
        for cp in custom:
            name = cp.get("name", "")
            if not name or name in providers:
                continue
            env_name = f"ALAN_CUSTOM_PROVIDER_{_name_hash(name)}_API_KEY"
            categories = tuple(
                ModelCategory(c)
                for c in normalize_categories(cp.get("categories", ()))
            )
            providers[name] = ProviderProfile(
                stable_id=name,
                display_name=cp.get("label", name),
                provider_type="openai_compatible",
                credential_env_name=env_name,
                endpoint_ref=cp.get("base_url") or None,
                provider_locality="unknown",
                priority=int(cp.get("priority", 0)),
                categories=categories,
                capabilities=ProviderCapability(
                    network_reachable="unknown",
                    auth_configured=(
                        "supported"
                        if os.environ.get(env_name, "").strip()
                        else "unsupported"
                    ),
                    local_process=UNKNOWN,
                    vision=(
                        SUPPORTED if ModelCategory.VISION in categories else UNKNOWN
                    ),
                    provenance=(
                        CapabilityProvenanceEntry(
                            capability="auth_configured",
                            state=(
                                "supported"
                                if os.environ.get(env_name, "").strip()
                                else "unsupported"
                            ),
                            source="config",
                        ),
                        *(
                            (
                                CapabilityProvenanceEntry(
                                    capability="vision",
                                    state=SUPPORTED,
                                    source="config",
                                ),
                            )
                            if ModelCategory.VISION in categories
                            else ()
                        ),
                    ),
                ),
                status="configured",
                last_check=None,
                health_result=None,
            )

        self._providers = providers

    def all(self) -> dict[str, ProviderProfile]:
        """Return all provider profiles (immutable copy)."""
        return dict(self._providers)

    def get(self, stable_id: str) -> ProviderProfile | None:
        """Return one provider profile by stable ID, or None."""
        return self._providers.get(stable_id)

    def names(self) -> tuple[str, ...]:
        """Return provider stable IDs in registration order."""
        return tuple(self._providers.keys())

    def available_names(self) -> tuple[str, ...]:
        """Return provider names whose status is 'available'."""
        return tuple(
            pid for pid, p in self._providers.items() if p.status == "available"
        )

    def update_status(self, stable_id: str, status: str, health_result: str | None = None) -> None:
        """Update a provider's status (runtime health check result)."""
        current = self._providers.get(stable_id)
        if current is None:
            return
        self._providers[stable_id] = ProviderProfile(
            stable_id=current.stable_id,
            display_name=current.display_name,
            provider_type=current.provider_type,
            credential_env_name=current.credential_env_name,
            endpoint_ref=current.endpoint_ref,
            provider_locality=current.provider_locality,
            priority=current.priority,
            categories=current.categories,
            capabilities=current.capabilities,
            status=status,
            last_check=datetime.now(),
            health_result=health_result,
        )


def _name_hash(name: str) -> str:
    """Short SHA-256-derived env name component for custom providers.

    Matches ``config._custom_provider_env()`` derivation: truncated SHA-256
    digest of the provider name. Value length matches the existing
    implementation so env names are consistent across AMI and config.
    """
    import hashlib

    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:20].upper()


# ---------------------------------------------------------------------------
# ModelRef — immutable model identity reference
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelRef:
    """Immutable reference to a requested model.

    provider_id identifies the provider; model_id identifies the exact model
    within that provider.  When model_id is None the selection is provider-only
    and the router ranks eligible models within that provider.
    """

    provider_id: str
    model_id: str | None = None


# ---------------------------------------------------------------------------
# RoutingCandidate — immutable, model-level routing candidate snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RoutingCandidate:
    """Immutable snapshot of one eligible model candidate with its score.

    Captures provider_id and model_id so the routing winner is identified at
    model granularity, not just provider granularity.  The score tuple (8
    slots) is computed once during routing preparation and never recomputed
    during execution.
    """

    provider_id: str
    model_id: str
    provider_profile: ProviderProfile  # frozen snapshot
    model_profile: ModelProfile  # frozen snapshot
    score: tuple[int | float, ...]  # eight slots, computed once


# ---------------------------------------------------------------------------
# PreparedRoutingDecision — immutable, produced once per request
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreparedRoutingDecision:
    """Immutable routing decision produced exactly once per request.

    Both ``router.complete()`` and ``router.stream()`` consume this same
    decision object; neither independently recomputes eligibility.

    ``authorization`` is runtime-only, trace-ID-bound request state: it is
    never persisted to ``ami_state.json`` and never survives the request or
    restart.
    """

    trace_id: str
    requested_model: ModelRef | None
    selection_mode: str  # "exact_model" | "provider_only" | "automatic"
    eligible_candidates: tuple[RoutingCandidate, ...]  # ranked, immutable
    winner: RoutingCandidate | None  # top candidate, None if no eligible
    local_only: bool
    allow_remote: bool
    max_cost: float | None  # authoritative configured maximum cost
    authorization: AuthorizationGrant | None  # runtime-only, never persisted
    category: ModelCategory
    complexity: int
    explanation: str  # short, human-observable, no chain-of-thought
    cloud_only: bool = False  # only remote (cloud) models are allowed
