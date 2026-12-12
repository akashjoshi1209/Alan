"""Deterministic recognition of model-management intents in user text.

Recognizes only explicit model-management command patterns with explicit
command verbs. Ordinary conversation mentioning model names (e.g. "I like
Qwen", "compare Qwen to Nemotron in my essay") does NOT trigger model-management
action unless it matches an explicit command pattern.

Triggers require an explicit command verb (``use``, ``switch to``, ``make ... my
default``, ``clear``, ``local only``, ``cloud only``) followed by a resolvable
model/provider identifier.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModelIntent:
    """Structured result of model-intent resolution."""

    action: str  # "select_model", "set_default", "clear_selection", "list_models",
                 # "model_details", "refresh_models", "compare_models",
                 # "model_history", "set_constraint"
    scope: str  # "temporary", "session", "persistent", "automatic"
    mode: str  # "exact_model", "provider_only", "automatic"
    provider_id: str | None = None
    model_id: str | None = None
    constraint: str | None = None  # "local_only" or "cloud_only"
    constraint_value: bool | None = None
    model1: str | None = None  # For compare: first model
    model2: str | None = None  # For compare: second model


# Explicit command verbs that trigger model-management actions.
_COMMAND_VERBS = (
    "use ",
    "switch to ",
    "make ",
    "clear ",
    "local only",
    "cloud only",
)

# Explicit command phrases (longest match wins).
_COMMAND_PATTERNS = [
    # (pattern, action, scope, mode)
    # Specific phrases first: the generic "use ..." selector below would
    # otherwise swallow "use automatic model selection" and try to resolve it
    # as a model name.
    (r"^(?:use\s+automatic\s+model\s+selection|clear\s+model\s+selection)$", "clear_selection", "automatic", None),
    (r"^(?:use)\s+(.+)$", "select_model", "temporary", None),
    (r"^(?:switch to)\s+(.+)$", "select_model", "session", None),
    (r"^(?:make\s+(.+?)\s+my\s+default)$", "set_default", "persistent", None),
    (r"^(?:clear\s+temporary\s+selection)$", "clear_temporary", "temporary", None),
    (r"^(?:clear\s+session\s+selection)$", "clear_session", "session", None),
    (r"^(?:clear\s+persistent\s+default)$", "clear_persistent", "persistent", None),
    (r"^(local\ only)$", "set_constraint", None, "local_only"),
    (r"^(cloud\ only)$", "set_constraint", None, "cloud_only"),
    (r"^(?:show\s+models|model\s+list)$", "list_models", None, None),
    (r"^(?:model\s+details)\s+(.+)$", "model_details", None, None),
    (r"^(?:refresh\s+models)$", "refresh_models", None, None),
    (r"^(?:compare)\s+(.+?)\s+(.+)$", "compare_models", None, None),
    (r"^(?:model\s+history)$", "model_history", None, None),
]


class ModelIntentResolver:
    """Deterministic recognition of model-management intents in user text.

    Recognizes only explicit model-management command patterns with explicit
    command verbs. Ordinary conversation mentioning model names does NOT trigger
    model-management action unless it matches an explicit command pattern.
    """

    def __init__(
        self,
        provider_registry: Any = None,
        model_registry: Any = None,
    ) -> None:
        self._providers = provider_registry
        self._models = model_registry

    def resolve(self, text: str) -> ModelIntent | None:
        """Resolve a user message into a model-management intent, or None.

        Returns None if the text does not match any explicit model-management
        command pattern.
        """
        text = text.strip()
        if not text:
            return None

        # Try each command pattern in order (longest/most specific first).
        for pattern, action, scope, mode in _COMMAND_PATTERNS:
            match = re.match(pattern, text, re.IGNORECASE)
            if match:
                groups = match.groups()
                return self._build_intent(action, scope, mode, groups, text)

        return None

    def _build_intent(
        self,
        action: str,
        scope: str | None,
        mode: str | None,
        groups: tuple[str, ...],
        original_text: str,
    ) -> ModelIntent | None:
        """Build a ModelIntent from a matched pattern."""

        if action == "select_model":
            target = groups[0].strip()
            provider_id, model_id = self._resolve_model_ref(target)
            return ModelIntent(
                action="select_model",
                scope=scope or "temporary",
                mode=mode or "exact_model",
                provider_id=provider_id,
                model_id=model_id,
            )

        if action == "set_default":
            target = groups[0].strip()
            provider_id, model_id = self._resolve_model_ref(target)
            return ModelIntent(
                action="set_default",
                scope="persistent",
                mode="exact_model",
                provider_id=provider_id,
                model_id=model_id,
            )

        if action == "clear_selection":
            return ModelIntent(
                action="clear_selection",
                scope="automatic",
                mode="automatic",
            )

        if action == "clear_temporary":
            return ModelIntent(
                action="clear_temporary",
                scope="temporary",
                mode="automatic",
            )

        if action == "clear_session":
            return ModelIntent(
                action="clear_session",
                scope="session",
                mode="automatic",
            )

        if action == "clear_persistent":
            return ModelIntent(
                action="clear_persistent",
                scope="persistent",
                mode="automatic",
            )

        if action == "set_constraint":
            # The pattern captures the phrase itself ("local only"); normalise
            # it back to the identifier used everywhere else.
            constraint_type = (
                groups[0].strip().lower().replace(" ", "_") if groups else None
            )
            if constraint_type == "local_only":
                return ModelIntent(
                    action="set_constraint",
                    scope=None,
                    mode=None,
                    constraint="local_only",
                    constraint_value=True,
                )
            elif constraint_type == "cloud_only":
                return ModelIntent(
                    action="set_constraint",
                    scope=None,
                    mode=None,
                    constraint="cloud_only",
                    constraint_value=True,
                )
            return None

        if action == "list_models":
            return ModelIntent(
                action="list_models",
                scope="read-only",
                mode="automatic",
            )

        if action == "model_details":
            target = groups[0].strip()
            provider_id, model_id = self._resolve_model_ref(target)
            return ModelIntent(
                action="model_details",
                scope="read-only",
                mode="automatic",
                provider_id=provider_id,
                model_id=model_id,
            )

        if action == "refresh_models":
            return ModelIntent(
                action="refresh_models",
                scope="read-only",
                mode="automatic",
            )

        if action == "compare_models":
            model1 = groups[0].strip()
            model2 = groups[1].strip()
            provider_id1, model_id1 = self._resolve_model_ref(model1)
            provider_id2, model_id2 = self._resolve_model_ref(model2)
            return ModelIntent(
                action="compare_models",
                scope="read-only",
                mode="automatic",
                model1=model_id1,
                model2=model_id2,
            )

        if action == "model_history":
            return ModelIntent(
                action="model_history",
                scope="read-only",
                mode="automatic",
            )

        return None

    def _resolve_model_ref(
        self, text: str
    ) -> tuple[str | None, str | None]:
        """Resolve a user-provided model reference to (provider_id, model_id).

        Returns (None, None) if the reference cannot be resolved unambiguously.
        """
        if not text:
            return None, None

        text = text.strip()

        # Check if it's an exact "provider:model" reference
        if ":" in text:
            parts = text.split(":", 1)
            provider_id = parts[0].strip()
            model_id = parts[1].strip()
            if provider_id and model_id:
                # Verify the provider exists
                if self._providers and self._providers.get(provider_id) is not None:
                    return provider_id, model_id
                # Provider not found - return None to indicate ambiguity
                return None, None

        # Check if it's just a model ID (no provider prefix)
        if self._models:
            # Search for exact model ID match across all providers
            matches = []
            for model_profile in self._models.all().values():
                if model_profile.model_id == text:
                    matches.append(model_profile)
                elif model_profile.display_name == text:
                    matches.append(model_profile)

            if len(matches) == 1:
                return matches[0].provider_id, matches[0].model_id
            elif len(matches) > 1:
                # Ambiguous - multiple models with same name/ID
                return None, None

        # Not found
        return None, None


# Convenience function for quick use
def resolve_model_intent(
    text: str,
    provider_registry: Any = None,
    model_registry: Any = None,
) -> ModelIntent | None:
    """Convenience function: resolve a user message into a model-management intent.

    Returns None if the text does not match any explicit model-management
    command pattern.
    """
    resolver = ModelIntentResolver(provider_registry, model_registry)
    return resolver.resolve(text)
