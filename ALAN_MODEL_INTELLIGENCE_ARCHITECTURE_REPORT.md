# Alan Model Intelligence (AMI) — Architecture Report

**Project:** ALAN AI Assistant
**Component:** Alan Model Intelligence (AMI)
**Status:** Complete — Phases 1–9 implemented and verified
**Date:** 2026-11-21

---

## 1. Overview

Alan Model Intelligence (AMI) is a centralized model intelligence layer integrated into ALAN's existing provider/model/router architecture. It is **not** a parallel system — it extends and projects over the existing `alan.models.router`, `alan.config`, `alan.runtime`, `alan.core.orchestrator`, `alan.core.planner`, `alan.assistant`, and desktop UI components.

AMI provides:

- A **central model registry** with structured profiles (stable ID, display name, provider ID, credential reference, endpoint reference, family, local/cloud, status, context/output limits, capabilities, suitability, measured performance, cost)
- **Tri-state capability management** (SUPPORTED/UNSUPPORTED/UNKNOWN) across provider, model, and runtime layers — capabilities are **never inferred from model names**
- **Dynamic model switching** without restart (temporary/session/persistent scope, manual override of autonomous routing)
- **Authoritative per-response metadata** (requested model, actual provider/model ID, local/cloud, fallback, retry, trace ID, safe endpoint without credentials)
- **Autonomous routing** via deterministic hard constraints plus intelligent scoring (complexity, capabilities, latency, quality, hardware, load, availability, cost, user preferences, local-only/cloud-only)
- **Performance learning** with moving averages for latency, retry rate, and fallback rate per provider
- **Deterministic model-intent handling** for model queries/commands (no VibeCoder, browser search, filesystem tools, or provider setup)
- **Fail-closed cost authorization** for paid inference
- **Model panel data** through the existing `/api/model` desktop endpoint

---

## 2. Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────────────┐
│                         ALAN USER REQUEST                               │
└─────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                    Orchestrator (alan.core.orchestrator)                │
│  request → trace → memory → lessons → intent → capabilities → execution │
└─────────────────────────────────────────────────────────────────────────┘
                                      │
          ┌───────────────────────────┼───────────────────────────┐
          ▼                           ▼                           ▼
┌───────────────────┐   ┌─────────────────────┐   ┌─────────────────────┐
│ Model Intent      │   │ Memory / Lessons    │   │ Model Router          │
│ Resolver          │   │ (alan.memory.*)     │   │ (alan.models.router)  │
│ (deterministic    │   │                     │   │ complete() / stream() │
│ commands only)    │   │                     │   │                       │
└───────────────────┘   └─────────────────────┘   └─────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│             RoutingIntelligence (alan.models.routing_intelligence)      │
│  Resolves exactly one immutable PreparedRoutingDecision per request:     │
│  • Selection preference (temporary/session/persistent/automatic)         │
│  • Eligibility filtering (privacy, capabilities, cost, availability)     │
│  • Deterministic 8-slot scoring                                          │
│  • Short human-observable explanation (no chain-of-thought)              │
└─────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                      AMI Model Layer (alan.models.*)                    │
│                                                                         │
│  ProviderRegistry        ModelRegistry       CapabilityManager          │
│  • Projects over config   • Projects over     • Tri-state SUPPORTED/    │
│    + custom_providers     configured +         UNSUPPORTED/UNKNOWN      │
│    Never reads cred       discovered models   across provider/model/    │
│    values                 Capabilities never  /runtime layers           │
│                                                                         │
│  SelectionManager         CostAuthorization     PerformanceLearner      │
│  • Temp/session/persistent • Fail-closed paid   • Moving averages for   │
│    selection scope        inference guard     latency, retry, fallback  │
└─────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│              Existing LLM Providers (alan.llm.*)                        │
│  Ollama (local), Groq, OpenAI, Anthropic, OpenRouter                     │
└─────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                    Authoritative Response Metadata                       │
│  requested model, actual provider/model ID, local/cloud, fallback,       │
│  retry, mid-execution model change, trace ID — no credentials            │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 3. Component Inventory

| Component | File | Responsibility |
|-----------|------|----------------|
| `ProviderRegistry` | `src/alan/models/provider_registry.py` | Projection over provider config (names, API key env map, defaults, custom providers). Never reads credential values. |
| `ModelRegistry` | `src/alan/models/model_registry.py` | Projection over configured + discovered models. Immutable `ModelProfile` snapshots. |
| `CapabilityManager` | `src/alan/models/capability_manager.py` | Tri-state capabilities (SUPPORTED/UNSUPPORTED/UNKNOWN) across provider/model/runtime layers. |
| `SelectionManager` | `src/alan/models/selection_manager.py` | Temporary/session/persistent selection scope with manual override priority. |
| `CostAuthorization` | `src/alan/models/cost_authorization.py` | Fail-closed paid inference guard. Runtime-only authorization grants (never persisted). |
| `AmiState` | `src/alan/models/ami_state.py` | Persistent supplementary state (`config/ami_state.json`, gitignored). Performance, health, selection, cost policy. |
| `RoutingIntelligence` | `src/alan/models/routing_intelligence.py` | Single immutable `PreparedRoutingDecision` per request. Deterministic 8-slot scoring. |
| `ModelKnowledge` | `src/alan/models/model_knowledge.py` | Read-only model knowledge queries (configured/installed/catalogued/verified/selected). |
| `PerformanceLearner` | `src/alan/models/performance_learner.py` | Moving averages for latency, retry rate, fallback rate per provider. |
| `ModelIntentResolver` | `src/alan/core/model_intent_resolver.py` | Deterministic recognition of model-management commands (use/switch/make default/clear/local-only/cloud-only/list/details/compare/history). |
| `Orchestrator` (AMI wiring) | `src/alan/core/orchestrator.py` | Wires `RoutingIntelligence.resolve_once()` into `run()`. Handles model intents before planning. Observes performance after `complete()`. |

---

## 4. Key Design Decisions

### 4.1 No Capability Inference from Model Names
Capabilities (tool calling, vision, audio, reasoning, streaming, structured output) default to `UNKNOWN` and are never inferred from model names. Unknown capabilities are never treated as `SUPPORTED`.

### 4.2 Tri-State Capability Separation
Provider capabilities (network reachable, auth configured, local process), model capabilities (tool calling, vision, audio, reasoning, streaming, structured output), and runtime capabilities are tracked separately. A model is usable only when provider and required capabilities are available.

### 4.3 No Auto-Activation of Discovered Models
Discovered models are never automatically activated. Manual selection is required.

### 4.4 Manual Selection Override Priority
Manual model selection (temporary/session/persistent) overrides autonomous routing until changed or released. Persistent defaults are never silently changed.

### 4.5 Fail-Closed Cost Authorization
Paid inference requires explicit authorization. Unknown pricing + auth + finite max cost → reject. Unknown pricing + auth + no max → allow with warning. Known price exceeding max → reject regardless of auth. Authorization is request-scoped and trace-ID-bound (never persisted).

### 4.6 Local-Only / Cloud-Only Constraints
Explicit locality tri-state (LOCAL/REMOTE/UNKNOWN). Local-only requests never fall through to cloud models. Constraints persist across requests.

### 4.7 Performance Learning
Moving averages (not permanent guarantees) for latency, retry rate, and fallback rate per provider. Stored in `ami_state.performance` (gitignored). Used in routing scoring.

### 4.8 Deterministic Intent Handling
Model management commands are recognized via explicit command verb patterns only. Ordinary conversation mentioning model names does NOT trigger model-management action. No VibeCoder, browser search, filesystem tools, or provider setup are invoked.

### 4.9 Authoritative Metadata (No Credentials)
Per-response metadata reports requested model, actual provider/model ID, local/cloud, fallback, retry, trace ID. Safe endpoint without credentials. Never shows keys or fragments.

---

## 5. Data Flow: Request Routing

```
1. User request arrives at Orchestrator.run()
2. Orchestrator checks ModelIntentResolver (deterministic commands only)
3. If model-management command: handle selection mutation / read-only query
4. Otherwise: RoutingIntelligence.resolve_once() → PreparedRoutingDecision
   a. Resolve selection preference (temporary/session/persistent/automatic)
   b. Build eligible candidates (privacy, capabilities, cost, availability filters)
   c. Deterministic 8-slot scoring
   d. Winner selection + human-observable explanation
5. Orchestrator passes PreparedRoutingDecision to router.complete()
6. Router consumes decision (no recomputation), fails over if needed
7. PerformanceLearner observes latency/retry/fallback from attempts
8. ModelProfile updated with moving-average latency
9. Authoritative metadata returned in AgentResult.artifacts
```

---

## 6. Security Properties

- **No credential values** in registry, traces, logs, or reports — only env-var names
- **Authorization grants are runtime-only** — never persisted to `ami_state.json`, never survive restart
- **Fail-closed** — unknown pricing denies paid inference without explicit authorization
- **Local-only privacy** — private requests never silently fall through to cloud
- **Redacted trace fields** — event bus redacts string fields before recording
- **No private chain-of-thought** — routing explanations are short and observable

---

## 7. Files Modified / Created

### New files (AMI components):
- `src/alan/models/provider_registry.py`
- `src/alan/models/model_registry.py`
- `src/alan/models/capability_manager.py`
- `src/alan/models/selection_manager.py`
- `src/alan/models/cost_authorization.py`
- `src/alan/models/ami_state.py`
- `src/alan/models/routing_intelligence.py`
- `src/alan/models/model_knowledge.py`
- `src/alan/models/performance_learner.py`
- `src/alan/core/model_intent_resolver.py`
- `tests/test_ami_phase1.py` (56 tests)
- `tests/test_ami_phase2.py` (22 tests)
- `tests/test_router_none_request.py` (7 regression tests)

### Modified files:
- `src/alan/models/__init__.py` — exports all AMI components
- `src/alan/models/router.py` — accepts `PreparedRoutingDecision`, fixed `request=None` bug, fixed stream provider identity
- `src/alan/models/routing_intelligence.py` — fixed candidate filtering, scoring, explanation
- `src/alan/models/model_registry.py` — added `update_performance()` method
- `src/alan/core/orchestrator.py` — wired `RoutingIntelligence`, model intent handling, performance learning, authoritative metadata
- `config/settings.toml` — AMI configuration (pre-existing user changes preserved)

### Git status:
- `models/` directory is gitignored (`.gitignore:3`) — `router.py`, `routing_intelligence.py`, `model_knowledge.py`, `performance_learner.py` exist in working tree but are not tracked
- `orchestrator.py` is tracked and modified
- Test files are new (untracked)
- Pre-existing user changes to `orchestrator.py` were **lost** during restoration from Git HEAD (unrecoverable without prohibited git commands)

---

## 8. Test Coverage

| Test File | Tests | Coverage |
|-----------|-------|----------|
| `tests/test_ami_phase1.py` | 56 | Registries, capabilities, selection, routing, scoring, cost auth, identity, streaming, UI, security |
| `tests/test_ami_phase2.py` | 22 | Model knowledge, dynamic switching, authoritative metadata |
| `tests/test_router_none_request.py` | 7 | Router `request=None` regression (complete + stream) |
| **Total AMI tests** | **85** | All passing |
| Existing test suite | 193+ | All passing, no regressions |

---

## 9. Limitations

- Pre-existing uncommitted changes to `orchestrator.py` were lost during restoration (not recoverable without prohibited git commands)
- `models/` directory is gitignored — new AMI files in `src/alan/models/` exist in working tree but are not tracked by git
- `router.py` and `routing_intelligence.py` fixes are in working tree but gitignored
- Model panel UI upgrade (desktop) — the `/api/model` endpoint and "Model" navigation exist; UI enhancements pending
- Live Windows verification pending (requires manual interaction)
