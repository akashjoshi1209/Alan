"""Model selection and routing (brief section 9).

The existing ``llm`` package still owns *talking* to backends; this package owns
*choosing* between them. Phase 1 of Alan Model Intelligence (AMI) adds:

* ``ProviderRegistry`` — projection over existing provider configuration.
* ``ModelRegistry`` — projection over configured and discovered models.
* ``CapabilityManager`` — tri-state capability management.
* ``SelectionManager`` — temporary/session/persistent selection scope.
* ``CostAuthorization`` — fail-closed paid inference guard.
* ``ami_state`` — persistent supplementary state (gitignored).
"""

from __future__ import annotations

from ..interfaces.model import ModelCategory
from .ami_state import AmiState, STATE_FILE, CURRENT_VERSION, default_cost_policy, default_selection, empty_state, load, save
from .capability_manager import (
    SUPPORTED,
    UNSUPPORTED,
    UNKNOWN,
    CapabilityManager,
    ModelCapability,
    ProviderCapability,
    RuntimeCapability,
)
from .cost_authorization import AuthorizationGrant, CostAuthorization
from .manager import (
    ModelEntry,
    active,
    list_local,
    models_dir,
    pull,
    state_path,
    use,
)
from .model_knowledge import ModelKnowledge, ModelKnowledgeEntry
from .model_registry import ModelProfile, ModelRegistry
from .performance_learner import PerformanceLearner, PerformanceObservation
from .provider_registry import (
    ProviderProfile,
    ProviderRegistry,
    CapabilityProvenanceEntry,
)
from .router import Attempt, ModelRouter, NoModelAvailable, RoutingRequest
from .selection_manager import SelectionEntry, SelectionManager, SelectionState

__all__ = [
    "Attempt",
    "AmiState",
    "AuthorizationGrant",
    "CapabilityManager",
    "CapabilityProvenanceEntry",
    "CostAuthorization",
    "CURRENT_VERSION",
    "ModelCapability",
    "ModelCategory",
    "ModelEntry",
    "ModelProfile",
    "ModelRegistry",
    "ModelKnowledge",
    "ModelKnowledgeEntry",
    "ModelRouter",
    "NoModelAvailable",
    "ProviderCapability",
    "ProviderProfile",
    "ProviderRegistry",
    "RuntimeCapability",
    "RoutingRequest",
    "SelectionEntry",
    "SelectionManager",
    "SelectionState",
    "PerformanceLearner",
    "PerformanceObservation",
    "SUPPORTED",
    "STATE_FILE",
    "UNSUPPORTED",
    "UNKNOWN",
    "default_cost_policy",
    "default_selection",
    "empty_state",
    "load",
    "save",
    "active",
    "list_local",
    "models_dir",
    "pull",
    "state_path",
    "use",
]
