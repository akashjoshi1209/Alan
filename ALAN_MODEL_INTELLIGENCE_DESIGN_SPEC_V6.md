# ALAN Model Intelligence (AMI) Design Specification — Revision 6

**Project:** C:\work\Alan  
**Status:** Draft — pending user approval  
**Branch:** python-core (uncommitted changes preserved)  
**Supersedes:** ALAN_MODEL_INTELLIGENCE_DESIGN_SPEC_V5.md  
**Related reports:** ALAN_PROVIDER_MODEL_INVENTORY.md, ALAN_PROVIDER_MODEL_INVENTORY.json, ALAN_RESPONSE_PROVENANCE_SECURITY_REMEDIATION_REPORT.md  
**Separate workstream:** Provider credential architecture and migration reports (pending)

---

## Revision history

| Revision | Date | Change summary |
|---|---|---|
| 1 | 2026-11-20 | Initial draft with 22 sections, 9 Mermaid diagrams, Group 1 decisions incorporated. |
| 2 | 2026-11-20 | Single routing resolution, event ownership redesign, tri-state selection/capability models, cost authorization, explicit locality tri-state, provider-health vs model-verification separation, complete data types, deterministic scoring, streaming lifecycle, time/TTFT separation, local-only/cloud-only persistence, intent disambiguation, test plan clarification, Section 21 confirmation updates. |
| 3 | 2026-11-20 | Model-level candidate granularity in PreparedRoutingDecision; deep immutability; corrected scoring tuple to eight slots (0–7); three distinct selection modes; fail-closed cost authorization decision table; provider/model locality precedence and fail-closed conflicts; performance scoring for unbenchmarked models; distinct selection clearing operations; confirmed prefer value type selection identity; API/pseudocode consistency review. |
| 4 | 2026-11-20 | Complete deep immutability for RoutingCandidate/PreparedRoutingDecision nested objects (provenance, suitability → tuple-based); missing-measurement scoring corrected so unbenchmarked models are not favored; unknown-pricing authorization fail-closed (unknown price + auth + finite max → reject; unknown price + auth + no max → allow with warning); authorization made genuinely request-scoped (removed paid_auth_granted from ami_state.json, runtime-only trace-ID-bound grants). |
| 5 | 2026-11-20 | Performance scoring replaced with measurement-availability-first deterministic comparison (unbenchmarked models cannot win merely because they lack measurements); maximum-cost enforcement expanded with estimated-vs-actual cost distinction and documented provider spending-limit limitations; request-scoped authorization strengthened by replacing `cost_authorized: bool` with an immutable `AuthorizationGrant` reference containing `trace_id`. |
| 6 | 2026-11-20 | Finite maximum-cost enforcement made explicit (conservatively bounded cost required before paid attempt; provider spending-limit limitations documented; estimated cost not sufficient verification); authorization expiry added (`expires_at`, authoritative clock, revalidation before every attempt); authorization scope reduced to `per_request` only (`per_session` removed as implementation option); maximum-cost authority unified (single authoritative maximum; `PreparedRoutingDecision.max_cost` and `AuthorizationGrant.max_cost` must agree; grant must never increase configured maximum). |

---

## 1. Executive summary

### Purpose

Alan Model Intelligence (AMI) is a centralized model intelligence layer for ALAN. It gives ALAN a structured, persistent model registry; explicit model capability management; deterministic model selection and switching; authoritative per-response model identity; performance intelligence with moving averages; an upgraded model management UI; and deterministic natural-language model-management intents.

AMI extends ALAN's existing provider/model/router architecture. It does not create a parallel provider registry, parallel model list, or shadow router. All AMI registries are projections/adapters over the existing configuration and runtime objects (`config.py`, `settings.toml`, `custom_providers.json`, `llm/__init__.py`, `models/router.py`, `runtime.py`, `assistant.py`).

### Scope

In scope:

- ProviderRegistry and ModelRegistry as in-memory projections over existing config.
- Model capability system with tri-state SUPPORTED / UNSUPPORTED / UNKNOWN, operator overrides, and capability provenance.
- Locality tri-state LOCAL / REMOTE / UNKNOWN replacing inferred custom-provider locality.
- Model discovery: separate discovered catalogue entries from configured, verified, unavailable, and currently usable models.
- Routing intelligence: hard constraints (privacy, local-only, cloud-only, capability requirements, cost authorization), deterministic scoring, hardware awareness, user preferences.
- Model selection and switching: three distinct modes (exact model, provider-only, automatic); temporary/session/persistent scope with corrected precedence (explicit > temporary > session > persistent > automatic).
- Request execution lifecycle for `Alan.ask()` and `Alan.stream()` with ranked routing used for both, consuming a single immutable prepared routing decision containing model-level candidates.
- Requested vs actual model identity, per-request attempt ledger, one authoritative completion event owned by the router.
- Streaming lifecycle: cancellation, partial output, errors, fallback before first chunk, metadata finalization.
- Performance tracker with moving averages, separate load time / TTFT / generation duration, exact tok/s calculation, unreliable measurement exclusion, unbenchmarked-model handling.
- Model management UI in `index.html`: active model, scope, capabilities, health, performance, details, controls.
- Deterministic natural-language model-management intent recognition with disambiguation from ordinary conversation.
- Security boundaries: credential references only, no secret values in state or metadata, redaction.
- Cost authorization policy: fail-closed decision table; unknown pricing never permits paid inference without explicit authorization; enforcement before every paid attempt including retries and fallback; finite maximum-cost enforcement requiring conservative bounding before paid generation.
- Failure modes and recovery; migration/rollout phases; acceptance criteria.
- 25 regression tests with mocks for external providers; safe read-only Ollama catalogue checks.

Out of scope (separate workstream, not bundled into AMI):

- Migration of the inline custom-provider API key in `custom_providers.json:17-22` out of the file.
- Addition of derived custom-provider env names to `_SECRET_ENV_NAMES` in `interfaces/types.py`.
- Provider credential architecture report and migration report (pending deliverables).
- Credential rotation, deletion, or regeneration.
- Per-session authorization scope (documented as future work only, not implemented in initial AMI).

### Design principles (preserved)

1. **No parallel architecture.** Registries wrap existing configuration and runtime objects; they are not independent sources of truth.
2. **Existing objects remain authoritative.** `config.py`, `settings.toml`, `custom_providers.json`, `runtime.build_router()`, `ModelRouter` remain the sources of truth for providers, models, priorities, and routing.
3. **Requested vs actual identity separate.** The model the user asked for is recorded separately from the model that actually executed.
4. **Unknown = UNKNOWN.** Capabilities are never inferred from model names. SUPPORTED/UNSUPPORTED/UNKNOWN only, with provenance.
5. **User constraints override automatic scoring.** Local-only, cloud-only, cost, and manual selection are hard constraints.
6. **Precedence corrected.** Explicit per-request instruction > temporary > session > persistent > automatic. Persistent never overrides temporary.
7. **Credentials never stored.** AMI state stores only env-var names, never values, fragments, or hashes.
8. **Measured ≠ guaranteed.** Benchmark figures (Ollama tok/s, TTFT) are initial observations, updated over time, not permanent guarantees.
9. **One authoritative completion event.** `MODEL_COMPLETED` is emitted once per request by the router.
10. **Per-request attempt ledger.** Attempt data is per-request, never cumulative across requests.
11. **Streaming uses ranked routing.** Same eligibility and winner resolution as non-stream; no `providers[0]` registration-order selection.

---

## 2. Current architecture

### 2.1 Existing components and responsibilities

| Component | File | Responsibility |
|---|---|---|
| Config layer | `src\alan\config.py` | `PROVIDER_NAMES`, `API_KEY_ENV`, `_PROVIDER_DEFAULTS`, `load_settings()`, `load_custom_providers()/save_custom_providers()`, `_custom_provider_env()` |
| Settings | `config\settings.toml` | Built-in provider blocks (openai, anthropic, groq, openrouter, ollama), model IDs, priorities, categories, local config |
| Custom providers | `config\custom_providers.json` | 9 custom provider definitions with name, label, base_url, model, priority, and one inline `api_key` literal (line 17-22) |
| Provider construction | `src\alan\llm\__init__.py` | `_NAMES` alias, `_construct()` maps names to provider classes |
| LLM providers | `src\alan\llm\cloud.py`, `local.py` | `OpenAIProvider`, `AnthropicProvider`, `OllamaProvider`; `available()`, `priority()`, `supports()`, `describe()`, `chat()`, `stream()` |
| Model interfaces | `src\alan\interfaces\model.py` | `ModelProvider`, `ModelCategory`, `as_model_provider()`, `RoutedModel` (redaction wrapper) |
| Model router | `src\alan\models\router.py` | `ModelRouter`, `RoutingRequest`, `eligible()`, `route()`, `complete()`, `stream()`, circuit breaker, `Attempt` records |
| Runtime | `src\alan\runtime.py` | `build_router()`, `build_runtime()`, `runtime.status()`, provider registration |
| Orchestrator | `src\alan\core\orchestrator.py` | `run()`, builds `RoutingRequest`, calls `router.complete()`, emits model events |
| Planner | `src\alan\core\planner.py` | Intent classification, `ModelCategory`, complexity scoring, tool planning |
| Assistant | `src\alan\assistant.py` | `Alan.ask()`, `Alan.stream()`, `last_response_meta`, `describe()`, `provider` accessor |
| Neon desktop | `src\alan\desktop\neon_server.py` | `/api/chat`, `/api/model`, `/api/status`, `/api/providers`, `/api/settings`, HTML injection |
| Neon UI | `src\alan\desktop\resources\neon\index.html` | Chat, settings, provider keys, custom providers, vision, model info view (read-only text dump) |
| Credentials | `src\alan\desktop\credentials.py` | `looks_like_api_key()`, `provider_setup_requested()`, `configure_provider_from_message()`, `save_provider_api_keys()` |
| Provider setup | `src\alan\provider_setup.py` | `maybe_handle()`, `_describe()`, `_finish()`, `reload_router()` |
| Types/redaction | `src\alan\interfaces\types.py` | `tools_disallowed()`, `redact()`, `_SECRET_ENV_NAMES` |
| Events | `src\alan\core\events.py` | Event bus, `MODEL_STARTED`, `MODEL_ROUTED`, `MODEL_COMPLETED`, `MODEL_COMPLETION_FAILED`, `MODEL_FAILED` |

### 2.2 Known gaps (from Phase 0 audits)

1. **Registry fragmentation:** No single structured provider/model registry. Capabilities inferred from model names in `as_model_provider()`.
2. **Double routing resolution:** `route()` at `orchestrator.py:399` and `complete()` at `router.py:294` independently recompute eligibility; can diverge.
3. **Streaming bypasses ranking:** `Alan.stream()` uses `router.providers[0]` (registration order), not ranked routing.
4. **Requested identity lost:** Requested model not recorded in artifacts or failure events; failure path uses `router.attempts[-1]`.
5. **Cumulative attempts:** `router.attempts` is a router-instance field, never cleared; not per-request.
6. **Double `MODEL_COMPLETED`:** Emitted by both router (`router.py:357-366`) and orchestrator (`orchestrator.py:526-535`).
7. **No switching intent:** No user-facing "select model", no temporary/session/persistent scope, no local-only/cloud-only toggles.
8. **No performance metrics:** `max_latency_ms` and `prompt_tokens` on `RoutingRequest` are unused; no TTFT/tok/s/token fields.
9. **Credential redaction gaps:** Derived custom-provider env names missing from `_SECRET_ENV_NAMES`; inline `api_key` in `custom_providers.json`.
10. **Unavailable models advertised:** Groq `llama-3.1-8b-instant` mismatch; NVIDIA gpt-oss retired 2026-11-18; omniroute-glm endpoint refused connection.
11. **Inferred locality:** Custom-provider locality is name-based (`ollama` = local), not explicit; `omniroute-glm` classified inconsistently across report vs router.
12. **Model panel is read-only text:** `index.html` model view dumps raw text; no selection, refresh, details, compare, history controls.

---

## 3. Target architecture

### 3.1 Architectural constraint (invariant)

AMI adds layers on top of the existing stack. Every AMI read resolves through existing config/runtime objects. Every AMI write that affects provider/model behavior goes through `runtime.build_router()` or `provider_setup.reload_router()`. AMI never constructs its own provider instances or its own router.

### 3.2 Layer diagram

```mermaid
graph TD
    subgraph UI [Desktop / Neon Web UI]
        UI1[/api/chat]
        UI2[/api/model]
        UI3[/api/status]
        UI4[index.html model panel]
    end
    subgraph AMI [Alan Model Intelligence - proposed]
        AMI1[ProviderRegistry - projection over config.py/custom_providers.json]
        AMI2[ModelRegistry - projection over configured models + catalogue]
        AMI3[CapabilityManager - tri-state SUPPORTED/UNSUPPORTED/UNKNOWN + overrides]
        AMI4[SelectionManager - temp/session/persistent scope + precedence]
        AMI5[RoutingIntelligence - single immutable routing decision per request with model-level candidates]
        AMI6[PerformanceTracker - moving averages + load/TTFT/duration + feedback]
        AMI7[ModelIntentResolver - deterministic model-management intents with disambiguation]
        AMI8[CostAuthorization - paid inference guard]
    end
    subgraph Core [Existing ALAN - authoritative]
        C1[assistant.Alan]
        C2[core.Orchestrator]
        C3[core.Planner]
        C4[models.ModelRouter]
        C5[llm.Providers]
    end
    subgraph Config [Existing config layer - authoritative]
        CFG1[config.py]
        CFG2[settings.toml]
        CFG3[custom_providers.json]
        CFG4[config/.env - credential values, never read by AMI]
    end
    subgraph State [AMI persistent state - proposed]
        ST1[config/ami_state.json - gitignored, versioned, supplementary only]
    end

    UI1 --> C1
    UI2 --> AMI4
    UI3 --> C2
    UI4 --> AMI4
    C1 --> C2
    C2 --> AMI5
    C3 --> AMI7
    C4 --> AMI5
    AMI5 --> AMI1
    AMI5 --> AMI2
    AMI5 --> AMI3
    AMI5 --> AMI6
    AMI5 --> AMI8
    AMI4 --> AMI1
    AMI4 --> AMI2
    AMI4 --> AMI6
    AMI6 --> ST1
    AMI8 --> ST1
    AMI1 -.-> CFG1
    AMI2 -.-> CFG1
    AMI2 -.-> CFG2
    AMI1 -.-> CFG3
    CFG4 -.-> AMI1
    C5 --> AMI1
    ST1 -.-> AMI3
    ST1 -.-> AMI4
    ST1 -.-> AMI6
    ST1 -.-> AMI8
```

### 3.3 Data flow (read path)

1. User sends chat via `/api/chat` or says "use model X".
2. `NeonHandler` parses message; `tools_disallowed()` determines `allowed_tools`.
3. `AMI7` (ModelIntentResolver) checks for model-management intent first with disambiguation (ordinary conversation mentioning model names does not trigger action). If matched, handle deterministically without planner/VibeCoder/browser/filesystem/provider-setup.
4. `AMI8` (CostAuthorization) evaluates cost policy against the selected candidate before execution.
5. Otherwise `Alan.ask()` → `Orchestrator.run()` → planner classifies category/complexity.
6. `AMI5` builds `RoutingRequest` with `prefer` from active selection, `local_only`/`allow_remote` from constraints, `max_cost` from cost policy.
7. `AMI5` resolves eligibility and ranked **model-level** candidates exactly once, producing an immutable `PreparedRoutingDecision`.
8. `AMI5` passes the same `PreparedRoutingDecision` to both `router.complete()` and `router.stream()`; neither recomputes eligibility.
9. `C4.complete()`/`stream()` executes with retries/fallback within the prepared decision; returns `(reply, actual_provider, meta)`.
10. Router emits one authoritative `MODEL_COMPLETED`; orchestrator does not duplicate.
11. `C1` populates `last_response_meta` with actual identity; `AMI6` records PerfRecord; `AMI4` clears temporary selection bound to trace ID.
12. UI renders response with metadata from `last_response_meta`.

---

## 4. Component responsibilities (proposed)

### 4.1 ProviderRegistry

- **File:** `src\alan\models\provider_registry.py` (proposed)
- **What it is:** In-memory projection over `config.PROVIDER_NAMES`, `config.API_KEY_ENV`, `config._PROVIDER_DEFAULTS`, `config.load_custom_providers()`, and `runtime.build_router()` candidates.
- **Responsibilities:**
  - Enumerate providers (built-in + custom) from existing config.
  - Expose `ProviderProfile` per provider: stable_id, display_name, provider_type, credential_env_name (reference only), endpoint_ref, provider-locality (LOCAL/REMOTE/UNKNOWN), priority, categories, capabilities, status, last_check, health result.
  - Never read or store credential values; only env-var names.
  - Reflect `available()` from the underlying provider instance (key presence for cloud, `/api/tags` probe for Ollama). Health check verifies provider reachability only.
  - Rebuilt on `reload_router()` or settings change; never an independent source of truth.
- **Relationships:** Owned by AMI5 (RoutingIntelligence); consulted by AMI4 (SelectionManager).

### 4.2 ModelRegistry

- **File:** `src\alan\models\model_registry.py` (proposed)
- **What it is:** In-memory projection over configured models (settings.toml + custom_providers.json) plus discovered catalogue entries (Ollama `/api_tags`, provider catalogues when reachable).
- **Responsibilities:**
  - Expose `ModelProfile` per model: stable_id, display_name, provider_id, model_id, family, model-locality (LOCAL/REMOTE/UNKNOWN), context/output limits, capabilities, suitability, measured perf, status, discovery_source.
  - Separate discovered catalogue entries from configured, verified, unavailable, and currently usable models.
  - Never infer capabilities from model names; default UNKNOWN.
  - Apply operator overrides from `ami_state.json`.
- **Relationships:** Owned by AMI5; consulted by AMI3 (capability filtering) and AMI4 (selection).

### 4.3 CapabilityManager

- **File:** `src\alan\models\capability_manager.py` (proposed)
- **What it is:** Manages tri-state capability separation across provider, model, and runtime layers.
- **Responsibilities:**
  - `ProviderCapability`: network reachable, auth configured, local process — each SUPPORTED/UNSUPPORTED/UNKNOWN.
  - `ModelCapability`: tool_calling, vision, audio, reasoning, streaming, structured_output — each SUPPORTED/UNSUPPORTED/UNKNOWN with provenance.
  - `RuntimeCapability`: execution, browser, coding — reuses existing ALAN `interfaces/capabilities.py` structures; not inferred from model names.
  - Apply operator overrides from `ami_state.json`.
  - A model is usable only when provider capability (available/auth) AND required model capability are both satisfied.
  - UNKNOWN capability must not be treated as SUPPORTED; unknown optional capabilities do not block ordinary text generation.
- **Relationships:** Consulted by AMI5 during eligibility filtering.

### 4.4 SelectionManager

- **File:** `src\alan\models\selection_manager.py` (proposed)
- **What it is:** Manages model selection scope and precedence with simultaneous scope storage and three distinct selection modes.
- **Responsibilities:**
  - Track three scopes simultaneously:
    - **Persistent:** stored in `ami_state.json`; survives restart.
    - **Session:** memory only; cleared when desktop session ends or restart.
    - **Temporary:** bound to one request/trace ID; cleared automatically after that request completes or fails.
  - Do not persist session or temporary selections.
  - Support three selection modes:
    - **Exact model selection:** strict constraint; provider_id + model_id; unavailable means honest error, never substitute.
    - **Provider-only selection:** restrict to that provider, then rank its usable models.
    - **Automatic selection:** rank all eligible candidates.
  - Scoring must not override an exact model request.
  - Precedence: explicit per-request instruction > temporary > session > persistent > automatic ranked routing.
  - Alias/display-name resolution must be unambiguous; fail honestly on ambiguity.
  - Expose distinct clear operations: `clear_temporary(trace_id)`, `clear_session()`, `clear_persistent()`, and `return_to_automatic(trace_id)` (returns current request to automatic without deleting persistent preferences).
  - Never delete a persistent preference unless the user explicitly requests that action.
  - UI displays selected model, scope, mode, and whether automatic routing is active.
- **Relationships:** Provides `prefer` and selection mode to AMI5; consulted by AMI7 for natural-language commands.

### 4.5 RoutingIntelligence

- **File:** `src\alan\models\routing_intelligence.py` (proposed)
- **What it is:** Produces a single immutable `PreparedRoutingDecision` per request containing model-level candidates; wraps `ModelRouter` without replacing it.
- **Responsibilities:**
  - Build `RoutingRequest` from planner category/complexity + SelectionManager `prefer`/mode + constraints + cost policy.
  - Hard constraints: privacy (local-only filter), capability requirements, cost authorization, local-only/cloud-only.
  - Resolve eligibility and ranked model-level candidates exactly once; output immutable `PreparedRoutingDecision` with ordered candidate list.
  - `router.complete()` and `router.stream()` consume the same `PreparedRoutingDecision`; neither recomputes eligibility.
  - Deterministic scoring: eight slots (0–7), defined in Section 8.
  - No LLM used for routing decisions.
  - Circuit breaker integration (existing `CLOSED`/`OPEN`/`HALF_OPEN`).
  - Revalidate execution-critical safety conditions (provider health, cost authorization) before each attempt without reranking or silently changing the winner.
- **Relationships:** Wraps `ModelRouter.eligible()`/`route()`/`complete()`/`stream()`; does not replace them. API changes required: `router.complete(prepared_decision)` and `router.stream(prepared_decision)` accept the prepared decision instead of recomputing.

### 4.6 PerformanceTracker

- **File:** `src\alan\models\performance_tracker.py` (proposed)
- **What it is:** Records and aggregates performance measurements.
- **Responsibilities:**
  - Record `PerfRecord` per request: provider, model, task_category, load_time_s, ttft_s, duration_s, prompt_tokens, completion_tokens, toks_per_s, retries, fallbacks, provider_error, feedback.
  - Separate model-loading time, TTFT, and generation duration (Section 11).
  - Exact tok/s calculation: `completion_tokens / generation_duration_s` when both available; otherwise None.
  - Moving averages per (provider, model, task_category); exclude unreliable measurements; handle unbenchmarked models without unintentionally favoring them.
  - No secrets in metrics.
  - Initial Ollama benchmarks seeded as measured observations, not guarantees.
  - Persisted to `ami_state.json`; rebuilt if corrupted.
- **Relationships:** Consulted by AMI5 scoring; UI displays estimated/measured speed.

### 4.7 ModelIntentResolver

- **File:** `src\alan\core\model_intent_resolver.py` (proposed)
- **What it is:** Deterministic recognition of model-management intents in user text with disambiguation from ordinary conversation.
- **Responsibilities:**
  - Recognize only explicit model-management command patterns with explicit command verbs.
  - Ordinary conversation mentioning model names (e.g., "I like Qwen", "compare Qwen to Nemotron in my essay") does NOT trigger model-management action unless it matches an explicit command pattern.
  - Must NOT invoke VibeCoder, browser search, filesystem tools, or provider setup.
  - Validated registry lookups, not only model-generated JSON.
  - Return structured intent (action, target model/provider, scope, mode) or None.
- **Relationships:** Consulted by `NeonHandler` before planner; handled by SelectionManager.

### 4.8 CostAuthorization

- **File:** `src\alan\models\cost_authorization.py` (proposed)
- **What it is:** Enforces cost policy to prevent accidental paid inference via a fail-closed decision table.
- **Responsibilities:**
  - Unknown model pricing: if `cost_per_1k_tokens` is None, treat as unknown; never permit paid inference without explicit authorization.
  - Maximum cost per request: operator-configurable limit; requests exceeding it are refused.
  - Explicit authorization for paid inference: user must opt in to paid cloud models; free/local models exempt.
  - Missing pricing must not mean zero cost; null maximum cost must not mean unlimited spending without authorization.
  - Enforce the policy immediately before every paid provider attempt, including retries and fallback.
  - Authorization applies to one request by default (runtime-only, trace-ID-bound); not stored persistently.
  - Authorization grants carry an expiry (`expires_at`); expired grants are rejected.
  - Maximum cost: `PreparedRoutingDecision.max_cost` (from persistent cost policy) is the authoritative configured maximum. `AuthorizationGrant.max_cost` (from the runtime grant) must never exceed it. If they disagree, fail closed.
- **Relationships:** Consulted by AMI5 during routing; consulted by SelectionManager for cloud model selection.

### 4.9 Model management UI (proposed changes to `index.html`)

- Active model/provider display with local/cloud badge, locality, selection scope, selection mode.
- Available models list, grouped by provider.
- Capabilities per model (tool/vision/audio/reasoning/streaming/structured output) with UNKNOWN shown as "unknown".
- Locality per model (LOCAL/REMOTE/UNKNOWN).
- Availability/health status (configured/verified/unavailable).
- Estimated/measured speed (tok/s, TTFT) marked as measured, not guaranteed.
- Controls: select exact model, select provider-only, set default (persistent), set for session, use for this request (temporary), clear temporary, clear session, clear persistent, return to automatic, local-only toggle, cloud-only toggle, refresh, details, compare, history.
- Never show keys or key fragments.
- Preserve existing visual design; additive controls only.

---

## 5. Data models (proposed)

### 5.1 Enums and shared types

```python
class CapabilityState(str, Enum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"

class LocalityState(str, Enum):
    LOCAL = "local"
    REMOTE = "remote"
    UNKNOWN = "unknown"

class ProviderStatus(str, Enum):
    CONFIGURED = "configured"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    KEY_MISSING = "key_missing"

class ModelStatus(str, Enum):
    DISCOVERED = "discovered"
    CONFIGURED = "configured"
    VERIFIED = "verified"
    UNAVAILABLE = "unavailable"
    RETIRED = "retired"

class SelectionScope(str, Enum):
    TEMPORARY = "temporary"    # one request/trace ID, auto-cleared
    SESSION = "session"        # memory only, until session ends
    PERSISTENT = "persistent"  # ami_state.json, survives restart
    AUTOMATIC = "automatic"    # no manual override

class SelectionMode(str, Enum):
    EXACT_MODEL = "exact_model"    # strict constraint; unavailable = honest error
    PROVIDER_ONLY = "provider_only"  # restrict to provider, rank its usable models
    AUTOMATIC = "automatic"        # rank all eligible candidates

class SuitabilityRating(str, Enum):
    SUITABLE = "suitable"
    UNSUITABLE = "unsuitable"
    UNKNOWN = "unknown"
```

### 5.2 Deeply immutable provenance representation

Frozen dataclasses are not deeply immutable when they contain mutable `dict` fields. All provenance mappings use immutable tuple-based representations that cannot be modified after construction.

**Capability provenance entry** (immutable tuple):
```python
@dataclass(frozen=True)
class CapabilityProvenanceEntry:
    capability: str          # e.g. "tool_calling", "vision"
    state: CapabilityState   # SUPPORTED / UNSUPPORTED / UNKNOWN
    source: str              # "operator_override" / "provider_reported" / "runtime_verified" / "unknown_unverified"
```

### 5.3 ProviderCapability (deeply immutable)

```python
@dataclass(frozen=True)
class ProviderCapability:
    network_reachable: CapabilityState = CapabilityState.UNKNOWN
    auth_configured: CapabilityState = CapabilityState.UNKNOWN
    local_process: CapabilityState = CapabilityState.UNKNOWN
    provenance: tuple[CapabilityProvenanceEntry, ...] = ()
    # Immutable tuple of (capability, state, source). Cannot be modified after construction.
```

### 5.4 ModelCapability (deeply immutable)

```python
@dataclass(frozen=True)
class ModelCapability:
    tool_calling: CapabilityState = CapabilityState.UNKNOWN
    vision: CapabilityState = CapabilityState.UNKNOWN
    audio: CapabilityState = CapabilityState.UNKNOWN
    reasoning: CapabilityState = CapabilityState.UNKNOWN
    streaming: CapabilityState = CapabilityState.UNKNOWN
    structured_output: CapabilityState = CapabilityState.UNKNOWN
    provenance: tuple[CapabilityProvenanceEntry, ...] = ()
    # Immutable tuple of (capability, state, source). Cannot be modified after construction.
```

### 5.5 Suitability (immutable tuple-based)

```python
@dataclass(frozen=True)
class SuitabilityEntry:
    task: str                # e.g. "coding", "planning", "conversation"
    rating: SuitabilityRating  # SUITABLE / UNSUITABLE / UNKNOWN
```

### 5.6 RuntimeCapability

```python
@dataclass(frozen=True)
class RuntimeCapability:
    execution: CapabilityState = CapabilityState.UNKNOWN
    browser: CapabilityState = CapabilityState.UNKNOWN
    coding: CapabilityState = CapabilityState.UNKNOWN
    # Reuses existing ALAN interfaces/capabilities.py concepts unchanged.
```

### 5.7 ProviderProfile (deeply immutable)

```python
@dataclass(frozen=True)
class ProviderProfile:
    stable_id: str
    display_name: str
    provider_type: str
    credential_env_name: str | None
    endpoint_ref: str | None
    provider_locality: LocalityState
    priority: int
    categories: tuple[ModelCategory, ...]   # immutable
    capabilities: ProviderCapability        # deeply frozen
    status: ProviderStatus
    last_check: datetime | None
    health_result: str | None
```

### 5.8 ModelProfile (deeply immutable)

```python
@dataclass(frozen=True)
class ModelProfile:
    stable_id: str
    display_name: str
    provider_id: str
    model_id: str
    family: str | None
    model_locality: LocalityState
    context_limit: int | None
    output_limit: int | None
    capabilities: ModelCapability           # deeply frozen
    suitability: tuple[SuitabilityEntry, ...]  # immutable tuple, not dict
    measured_toks_per_s: float | None
    measured_ttft_s: float | None
    measured_load_time_s: float | None
    measured_latency_s: float | None
    cost_per_1k_tokens: float | None        # None = unknown pricing
    last_success: datetime | None
    status: ModelStatus
    discovery_source: str | None
```

### 5.9 ModelRef

```python
@dataclass(frozen=True)
class ModelRef:
    provider_id: str
    model_id: str | None   # None = provider-only selection
```

### 5.10 AuthorizationGrant (immutable, request-scoped, expiry-bound)

Replaces the insufficient `cost_authorized: bool` in `PreparedRoutingDecision`. An authorization grant is bound to a single trace_id, carries an expiry, and cannot be transferred to another request.

```python
@dataclass(frozen=True)
class AuthorizationGrant:
    trace_id: str              # Must match the current request's trace_id exactly.
    authorized_at: datetime    # When the grant was issued (request-scoped).
    expires_at: datetime       # When the grant expires; calculated from authorized_at + TTL.
    max_cost: float | None     # Maximum cost permitted for this grant; must not exceed PreparedRoutingDecision.max_cost.
    scope: str                 # "per_request" only; grants never extend beyond one request.
```

**Expiry calculation:**
- `expires_at = authorized_at + TTL` where TTL is a short, operator-configured duration (recommended: the lifetime of a single request, e.g., 300 seconds).
- The system clock (`time.monotonic()` or equivalent monotonic clock) is authoritative for expiry checks; wall-clock time is not used to avoid skew from system time changes.
- A grant with `expires_at <= now` is expired and must be rejected.
- A grant with `expires_at` in the future relative to `authorized_at` (future-dated) is malformed and must be rejected.
- A grant missing `expires_at` or with an unparseable value is malformed and must be rejected.

### 5.11 RoutingCandidate (model-level, immutable snapshot)

```python
@dataclass(frozen=True)
class RoutingCandidate:
    provider_id: str
    model_id: str
    provider_profile: ProviderProfile   # frozen snapshot
    model_profile: ModelProfile         # frozen snapshot
    score: tuple[int | float, ...]      # eight slots, computed once
```

### 5.12 SelectionState

```python
@dataclass
class SelectionState:
    persistent: SelectionEntry | None     # stored in ami_state.json
    session: SelectionEntry | None        # memory only
    temporary: dict[str, SelectionEntry] | None  # keyed by trace_id; auto-cleared

@dataclass
class SelectionEntry:
    provider_id: str
    model_id: str | None
    mode: SelectionMode
    set_at: datetime
    trace_id: str | None                  # set only for temporary selections
```

### 5.13 PreparedRoutingDecision (immutable, produced once per request)

`cost_authorized: bool` is removed. Authorization is resolved through an immutable `AuthorizationGrant` reference bound to the request's trace_id. `max_cost` is the authoritative configured maximum cost from the persistent cost policy.

```python
@dataclass(frozen=True)
class PreparedRoutingDecision:
    trace_id: str
    requested_model: ModelRef | None
    selection_mode: SelectionMode
    eligible_candidates: tuple[RoutingCandidate, ...]   # ranked, immutable, model-level
    winner: RoutingCandidate | None                     # top candidate, None if no eligible
    local_only: bool
    allow_remote: bool
    max_cost: float | None        # Authoritative configured maximum cost from cost policy. Single source of truth.
    authorization: AuthorizationGrant | None   # Runtime-only, trace-ID-bound grant; never persisted.
    category: ModelCategory
    complexity: int
    explanation: str          # short, human-observable, no CoT
```

**Maximum-cost authority invariant:**
- `PreparedRoutingDecision.max_cost` is the single authoritative maximum cost for the request, derived from `ami_state.json` `cost_policy.max_cost_per_request`.
- `AuthorizationGrant.max_cost` (if present) must satisfy `grant.max_cost <= decision.max_cost` whenever both are non-None. A grant must never increase the configured request maximum.
- If `decision.max_cost` is None and `grant.max_cost` is non-None, the grant is inconsistent with the policy and must be rejected (fail closed).
- If both are None, no operator-imposed cost cap applies, but authorization is still required for paid inference.

### 5.14 AttemptRecord

```python
@dataclass(frozen=True)
class AttemptRecord:
    provider: str
    model: str
    outcome: str              # "success", "transient_error", "fatal_error"
    error: str | None         # redacted
    load_time_s: float | None
    ttft_s: float | None      # streaming only
    duration_ms: float
    retry_number: int         # within this request only
```

### 5.15 RoutingDecision (result of consuming PreparedRoutingDecision)

```python
@dataclass(frozen=True)
class RoutingDecision:
    trace_id: str
    requested_model: ModelRef | None
    actual_provider: str | None
    actual_model: str | None
    local: bool | None
    fallback: bool
    retry_count: int
    attempts: tuple[AttemptRecord, ...]   # per-request, not cumulative
    completion_event: str | None          # "MODEL_COMPLETED" / "MODEL_COMPLETION_FAILED" / "MODEL_CANCELLED"
    explanation: str
```

### 5.16 PerfRecord

```python
@dataclass
class PerfRecord:
    provider: str
    model: str
    task_category: str
    load_time_s: float | None
    ttft_s: float | None
    duration_s: float
    prompt_tokens: int | None
    completion_tokens: int | None
    toks_per_s: float | None
    retries: int
    fallbacks: int
    provider_error: str | None            # redacted
    feedback: str | None
    timestamp: datetime
```

### 5.17 AMI state file (`config/ami_state.json`, proposed, gitignored)

```json
{
  "version": 6,
  "capability_overrides": {
    "groq-llama-3.1-8b-instant": {
      "tool_calling": "supported",
      "vision": "unsupported",
      "provenance": "operator_override"
    }
  },
  "locality_overrides": {
    "omniroute-glm": "unknown"
  },
  "performance": {
    "ollama-qwen3.5-0.8b": {
      "toks_per_s": 34.0,
      "ttft_s": 0.2,
      "load_time_s": 1.5,
      "samples": 5,
      "last_measured": null
    }
  },
  "health": {
    "groq": {"last_check": null, "status": "available"},
    "nvidia-gpt-oss": {"last_check": null, "status": "unavailable", "reason": "retired 2026-11-18"}
  },
  "selection": {
    "persistent": {"provider_id": "ollama", "model_id": "qwen3.5:4b", "mode": "exact_model", "set_at": null},
    "session": null,
    "temporary": {}
  },
  "cost_policy": {
    "max_cost_per_request": null,
    "require_explicit_paid_auth": true,
    "default_auth_scope": "per_request"
  }
}
```

### 5.18 Persistence rules

- `ami_state.json` is supplementary only; never duplicates provider definitions, endpoints, priorities, or credential values.
- File is gitignored; versioned (`version` field); validated on load; safe to rebuild if corrupted.
- Persistent selection stored here; session and temporary selections are memory-only and never written.
- Credential values never enter AMI state or metadata. Only `credential_env_name` references.
- Performance and health data are measured observations, not guarantees.
- `cost_policy` contains only persistent policy configuration (`max_cost_per_request`, `require_explicit_paid_auth`, `default_auth_scope`). Authorization grants (`AuthorizationGrant`) are runtime-only, trace-ID-bound request state and are never written to `ami_state.json`.
- Authorization scope is `per_request` only. `per_session` is not persisted and is not implemented in the initial AMI.

---

## 6. Model capability system

### 6.1 Three-layer separation

| Layer | What it describes | Examples | Existing location |
|---|---|---|---|
| Provider capability | What the provider/endpoint can reach | network reachable, auth configured, local process | `Provider.available()`, `local` flag |
| Model capability | What the model can do | tool_calling, vision, audio, reasoning, streaming, structured_output | Currently inferred from name in `as_model_provider()` — to be replaced |
| Runtime capability | What ALAN can execute locally | execution, browser, coding | `interfaces/capabilities.py` (unchanged, reused) |

### 6.2 Tri-state capability values

All provider and model capabilities use tri-state:
- **SUPPORTED:** Evidence exists (operator override, provider-reported, or runtime-verified) that the capability works.
- **UNSUPPORTED:** Evidence exists that the capability does not work.
- **UNKNOWN:** No evidence either way. Default for all capabilities.

### 6.3 RuntimeCapability (separate)

`RuntimeCapability` describes ALAN's own execution abilities (execution, browser, coding) and reuses existing `interfaces/capabilities.py` structures. It is not derived from model names and is not part of model capability evaluation.

### 6.4 Provenance

Every non-UNKNOWN capability carries provenance:
- `operator_override`: Declared in `ami_state.json` capability_overrides.
- `provider_reported`: Reported by the provider implementation.
- `runtime_verified`: Verified by a successful runtime call exercising the capability.
- `unknown_unverified`: Default; no evidence.

Provenance is stored as an immutable tuple of `CapabilityProvenanceEntry` (Section 5.2), not a mutable dict.

### 6.5 Rules

1. Capabilities are never inferred from model names. `as_model_provider()` `_infer_categories()` fallback is replaced by registry lookup; unknown stays UNKNOWN.
2. An UNKNOWN capability must not be treated as SUPPORTED. A model with unknown vision is not selected for vision tasks.
3. Unknown optional capabilities do not block ordinary text generation when the model is otherwise usable.
4. A model is usable only when provider capability (available/auth) AND required model capability are both satisfied.
5. Existing verified capabilities may be retained only when supported by actual configuration or test evidence, not by prior name inference.
6. Capability evaluation happens at eligibility time in AMI5 (RoutingIntelligence).

### 6.6 Capability evaluation diagram

```mermaid
flowchart TD
    A[Task requires capability] --> B{Capability state for model?}
    B -->|SUPPORTED| C[Provider available & auth?]
    B -->|UNKNOWN| D[Block for required capability<br/>Allow for optional text gen]
    B -->|UNSUPPORTED| E[Exclude model]
    C -->|Yes| F[Model eligible]
    C -->|No| E
    D -->|Required| E
    D -->|Optional| F
```

### 6.7 Trade-offs

- Conservative (all UNKNOWN by default): Safe but may block tool/vision use until proven. Mitigated by operator override file and optional-capability rule.
- Aggressive (infer from name): Faster UX but violates the UNKNOWN rule and risks selecting a model for a task it cannot perform. Rejected.

---

## 7. Model discovery and availability

### 7.1 Five model categories

| Category | Definition | Source | Example |
|---|---|---|---|
| Discovered | Catalogue entries observed from provider endpoints or Ollama `/api_tags`; not necessarily configured | Ollama `/api_tags`, provider catalogues when reachable | `qwen3.5:9b` from Ollama tags |
| Configured | Listed in `settings.toml` or `custom_providers.json`; may or may not be available | `config.py`, `settings.toml`, `custom_providers.json` | `groq/llama-3.1-8b-instant` |
| Verified | Configured and confirmed available at runtime (provider `available()` returned true) | `provider.available()` probe | `ollama/qwen3.5:4b` |
| Unavailable | Configured but provider reports unavailable, key missing, endpoint refused | `available()` false, endpoint errors | `omniroute-glm` (connection refused) |
| Retired | Configured but endpoint/model retired with known date | Retirement date | `nvidia-gpt-oss` (retired 2026-11-18) |
| Currently usable | Verified + passes capability + constraint + cost filters for the current request | Runtime eligibility at request time | Varies per request |

### 7.2 Provider health vs model inference verification

- **Provider health check:** Confirms the provider endpoint is reachable and credentials are present. Does NOT prove every model on that provider is usable.
- **Model inference verification:** Requires a successful call (or explicit operator override) confirming a specific model can generate. A model is `VERIFIED` only when inference has succeeded or operator override confirms it.
- A `VERIFIED` provider does not imply all its models are `VERIFIED`. Each model's status is tracked independently in `ModelProfile.status`.

### 7.3 Catalogue vs usable (rule)

Discovered catalogue entries are never advertised as usable until they pass: configured OR explicitly added, provider available/healthy, required capabilities satisfied, cost authorized, and hard constraints met. The UI must show separate counts: discovered, configured, verified, unavailable, retired, currently usable.

### 7.4 Handling specific known cases

- `groq` / `llama-3.1-8b-instant`: Configured in settings.toml but reported unavailable; mark unavailable, do not advertise as usable.
- `nvidia-gpt-oss` / `openai/gpt-oss-20b`: Retired 2026-11-18T08:00:00Z; mark retired/unavailable with reason.
- `omniroute-glm` / `cfp/zai-org/glm-5.2`: Endpoint refused connection (WinError 10061); mark unavailable. Locality UNKNOWN (not inferred as local).
- Ollama models (`qwen3.5:0.8b`, `2b-q4_K_M`, `4b`, `9b`, `qwen2.5-coder:7b`): Verified via `/api_tags`; measured tok/s recorded as initial benchmarks.

### 7.5 Locality tri-state and precedence

Replace inferred custom-provider locality with explicit LOCAL / REMOTE / UNKNOWN:
- **LOCAL:** Model runs on this machine (Ollama built-in).
- **REMOTE:** Model runs on a provider endpoint (Groq, OpenAI, Anthropic, OpenRouter, NVIDIA).
- **UNKNOWN:** Locality cannot be determined from config; not treated as local.

**Precedence between provider locality and model locality:**
- Provider locality takes precedence for routing-level privacy decisions (local_only/cloud_only filters).
- Model locality is informative; a remote provider cannot become local merely because a model has a local-sounding name.
- Unknown must never be assumed local. For local-only requests, provider UNKNOWN and model UNKNOWN both fail closed (excluded).
- Locality conflicts (e.g., provider REMOTE but model name suggests local) fail closed for local-only requests.

### 7.6 Discovery flow

```
Ollama /api_tags → discovered local models (provider_locality=LOCAL, model_locality=LOCAL)
Provider catalogues (read-only GET) → discovered cloud models (provider_locality=REMOTE, model_locality=REMOTE)
settings.toml + custom_providers.json → configured models
provider.available() → verified / unavailable
capability + constraint + cost filter → currently usable (per request)
```

---

## 8. Routing algorithm

### 8.1 Immutable prepared routing decision

Eligibility and ranked model-level candidates are resolved **exactly once per request** by `RoutingIntelligence`, producing an immutable `PreparedRoutingDecision` containing `RoutingCandidate` objects (each with exact `provider_id` and `model_id`). Both `router.complete()` and `router.stream()` consume this same decision object; neither independently recomputes eligibility.

Required API changes (backward-compatible via overloads/defaults):

| Current API | Proposed API | Change |
|---|---|---|
| `router.complete(request, ...)` | `router.complete(prepared: PreparedRoutingDecision, ...)` | Accepts prepared decision; optional legacy `RoutingRequest` fallback for backward compatibility |
| `router.stream(request, ...)` | `router.stream(prepared: PreparedRoutingDecision, ...)` | Accepts prepared decision; optional legacy fallback |
| `router.eligible(request)` | `router.eligible(prepared: PreparedRoutingDecision)` | Returns pre-ranked model-level candidates from prepared decision |
| `Orchestrator.run()` | Calls `RoutingIntelligence.resolve_once()` once, passes result to both `complete()`/`stream()` | Single resolution point |

Backward compatibility: Legacy `RoutingRequest`-based calls continue to work by internally constructing a `PreparedRoutingDecision` from the request. New code paths always use the prepared decision.

### 8.2 Eligibility (hard constraints, applied in order)

1. **Provider availability:** `provider.available()` must be true.
2. **Circuit breaker:** `OPEN` providers skipped; `HALF_OPEN` allowed one trial.
3. **Privacy filter:** If `local_only` or `allow_remote=False`, remote providers excluded (never ranked lower — never considered). Provider UNKNOWN and model UNKNOWN both fail closed for local-only requests.
4. **Capability filter:** Required model capabilities must be SUPPORTED (not UNKNOWN/UNSUPPORTED).
5. **Cost authorization:** `CostAuthorization` check passes (fail-closed, Section 8.7); no paid calls without explicit authorization; `max_cost_per_request` not exceeded. Revalidated before every attempt.
6. **Local-only/cloud-only preference:** Applied as hard filters using provider/model locality precedence (Section 7.5).
7. **Manual preference:** If `prefer` is set (provider name or exact model ID), filter to matching candidates based on selection mode.

### 8.3 Selection modes (distinct, non-overridable)

| Mode | Behavior | Unavailable handling |
|---|---|---|
| Exact model selection | Strict constraint on provider_id + model_id only | Honest error; never substitute |
| Provider-only selection | Restrict to that provider, rank its usable models | Rank remaining usable models; honest error if none usable |
| Automatic selection | Rank all eligible candidates | Honest error if no eligible candidates |

Scoring must not override an exact model request. If exact model is selected, that candidate is the only eligible candidate (or none if unavailable).

### 8.4 Deterministic scoring (eight slots, 0–7)

Score tuple compared left to right (lower wins at each slot):

| Slot | Signal | Direction | Details |
|---|---|---|---|
| 0 | `prefer` match | exact match = -100, no match = 0 | From SelectionManager active selection |
| 1 | Capability match | required capability SUPPORTED = 0, else +10 | Specialist bonus |
| 2 | Operator `priority` | lower wins | From settings.toml / custom_providers.json |
| 3 | Performance | see Section 8.5 | Measurement availability checked before value; unbenchmarked never favored |
| 4 | Latency | see Section 8.5 | Measurement availability checked before value; unbenchmarked never favored |
| 5 | Cost | cost_per_1k_tokens | Lower = better; unknown pricing = +10 penalty (never auto-select paid without auth) |
| 6 | Locality | local = -1, remote = 0, unknown = +5 | Tie-break only; unknown never preferred over known |
| 7 | Registration order | insertion index | Final deterministic tie-break |

### 8.5 Performance and latency scoring (measurement-availability-first)

Measurement availability is compared **before** measurement values. An unbenchmarked model never wins merely because it lacks a measurement. The scoring strategy:

**Slot 3 — Performance (toks_per_s):**
- If both candidates have measurements: compare `1 / toks_per_s` (lower is better; higher toks_per_s = lower score).
- If exactly one candidate has a measurement: the measured candidate scores lower (better) at this slot regardless of how slow its measurement is. The unbenchmarked candidate receives a score that is strictly worse than any finite measured value.
- If neither candidate has a measurement: both score 0 at this slot (tie; proceed to slot 4).

**Slot 4 — Latency (latency_s):**
- If both candidates have measurements: compare `latency_s` directly (lower is better).
- If exactly one candidate has a measurement: the measured candidate scores lower (better) at this slot regardless of how high its latency is. The unbenchmarked candidate receives a score that is strictly worse than any finite measured value.
- If neither candidate has a measurement: both score 0 at this slot (tie; proceed to slot 5).

**Implementation rule:** For slots 3 and 4, compute a two-part comparison key `(has_measurement, value)` where `has_measurement` is `0` (measured, preferred) or `1` (unbenchmarked, deferred). Compare `has_measurement` first; only if both candidates have the same measurement status do compare the actual values. This guarantees that a measured model — even one measuring 0.01 tokens/second or 600 seconds latency — always scores better than an unbenchmarked model at that slot.

### 8.6 Examples: measurement-availability-first scoring

**Example 1: Extremely slow measured model vs unbenchmarked model**

| Model | toks_per_s | Slot 3 key (has_measurement, value) | Winner |
|---|---|---|---|
| Measured model A | 0.01 | (0, 100.0) | **A** |
| Unbenchmarked model B | None | (1, N/A) | B loses |

Even though model A measures 0.01 tokens/second (inverse score 100), it beats model B because `has_measurement = 0` is compared first and wins over `has_measurement = 1`. An unbenchmarked model never wins merely because it lacks a measurement.

**Example 2: High-latency measured model vs unbenchmarked model**

| Model | latency_s | Slot 4 key (has_measurement, value) | Winner |
|---|---|---|---|
| Measured model A | 600.0 | (0, 600.0) | **A** |
| Unbenchmarked model B | None | (1, N/A) | B loses |

Model A's 600-second latency still beats an unbenchmarked model because measurement availability is compared first.

**Example 3: Two measured models, normal comparison**

| Model | toks_per_s | Slot 3 score | Winner |
|---|---|---|---|
| Model A | 5.0 | 1/5.0 = 0.20 | **A** |
| Model B | 30.0 | 1/30.0 ≈ 0.03 | B |

When both candidates have measurements, the actual values are compared normally (lower inverse toks_per_s = better).

**Example 4: Operator priority dominates performance**

| Model | Priority | toks_per_s | Slot 2 score | Slot 3 comparison | Winner |
|---|---|---|---|---|---|
| Model A (measured) | 0 | 5.0 | 0 | (0, 0.20) | **A** |
| Model B (measured) | 10 | 30.0 | 10 | (0, 0.03) | B |

Operator priority (slot 2) is consulted before performance (slot 3). A higher-priority model with worse measured performance still wins.

**Example 5: Registration order as final tie-break only**

| Model | toks_per_s | Slot 3 comparison | All other slots equal | Winner |
|---|---|---|---|---|
| Model A | 10.0 | (0, 0.10) | Equal | **A** (registered first) |
| Model B | 10.0 | (0, 0.10) | Equal | B loses (registered second) |

When all slots 0–6 are identical, registration order (slot 7) breaks the tie. Registration order never overrides any earlier slot.

**Example 6: Neither candidate has a measurement**

| Model | toks_per_s | Slot 3 comparison | Winner |
|---|---|---|---|
| Model A | None | (1, N/A) | Tie at slot 3; proceed to slot 4 |
| Model B | None | (1, N/A) | Tie at slot 3; proceed to slot 4 |

When neither candidate has a measurement, both score identically at slot 3 and the comparison proceeds to subsequent slots.

### 8.7 Cost authorization integration (fail-closed)

Cost authorization is enforced as a hard constraint before eligibility (slot 5 scoring) AND revalidated immediately before every paid provider attempt, including retries and fallback:

| Condition | Pricing known? | Price <= max_cost? | Authorization grant valid? | Grant not expired? | Decision |
|---|---|---|---|---|---|
| Free/local model | Yes/No | N/A | N/A | N/A | Allow |
| Paid model, price known | Yes | Yes | Yes (trace_id matches) | Yes | Allow |
| Paid model, price known | Yes | Yes | No / missing / trace_id mismatch | — | Refuse (no valid auth) |
| Paid model, price known | Yes | Yes | Yes | No (expired) | Refuse (expired grant) |
| Paid model, price known | Yes | No | Yes | Yes | Refuse (exceeds max) |
| Paid model, price unknown | No | N/A | No | — | Refuse (unknown pricing, no auth) |
| Paid model, price unknown | No | N/A | Yes | Yes + finite max_cost | Reject (limit cannot be verified against unknown price) |
| Paid model, price unknown | No | N/A | Yes | Yes + no max_cost | Allow with explicit warning |
| Paid model, max_cost null | Yes/No | N/A | No | — | Refuse (no auth) |

- Authorization is **request-scoped** (runtime-only, trace-ID-bound). It does not persist across requests or restarts (Section 5.17, Section 8.9).
- Null maximum cost does NOT mean unlimited spending without authorization; authorization is still required.
- Unknown price + authorization + no maximum cost: allow only with an explicit warning to the user.
- Unknown price + authorization + finite maximum cost: reject because the limit cannot be verified against an unknown price.
- Do not treat missing pricing as zero cost.
- Authorization grant `trace_id` must match the current request's `trace_id`; mismatched, expired, or missing grants are rejected.
- **Grant expiry:** `grant.expires_at` must be in the future relative to the authoritative clock. Expired, missing, malformed, or future-dated grants are rejected.

### 8.8 Maximum-cost enforcement (explicit and conservative)

Maximum-cost enforcement distinguishes four distinct concepts:

| Concept | Definition | When known |
|---|---|---|
| **Estimated cost** | `prompt_tokens * cost_per_1k_prompt + completion_tokens * cost_per_1k_completion) / 1000`, computed before generation using best-known token counts | Before each paid attempt |
| **Conservatively bounded cost** | An upper bound on cost that accounts for unknown completion tokens (e.g., max expected output tokens × price). Used to verify a finite maximum before generation. | Before each paid attempt |
| **Actual reported cost** | Cost reported by the provider after generation completes | After generation |
| **Provider-enforced spending limit** | A hard cap the provider enforces mid-generation (e.g., stop when spend reaches X). Not assumed by ALAN. | Provider capability, not guaranteed |

#### Pre-request cost estimation

Before each paid provider attempt, the estimated cost is computed:

```
estimated_cost = (prompt_tokens * cost_per_1k_prompt + completion_tokens * cost_per_1k_completion) / 1000
```

- If `cost_per_1k_tokens` is a single value, it applies to both prompt and completion tokens.
- The estimate uses the best-known token counts at the time of estimation.

#### Token count handling (finite maximum-cost enforcement)

| Situation | prompt_tokens | completion_tokens | Conservative bound | Enforcement decision |
|---|---|---|---|---|
| Both known | Known | Known | Exact estimate | Compare against max_cost; allow if within, reject if exceeded |
| prompt known, completion unknown (streaming) | Known | Unknown | `prompt_tokens * price + max_output_tokens * price` where max_output_tokens is an operator-configured or provider-declared upper bound | Allow only if conservative bound <= max_cost AND provider supports hard spending limit OR conservative bound is verified; otherwise reject |
| prompt unknown | Unknown | Unknown | Cannot bound | Fail closed: reject paid attempt |
| Both unknown | Unknown | Unknown | Cannot bound | Fail closed: reject paid attempt |

#### Finite maximum-cost enforcement rule

**If a finite `max_cost_per_request` is configured:**

1. Before every paid attempt (including retries and fallback), compute the conservatively bounded cost.
2. If the bounded cost cannot be computed (missing token counts or unknown pricing), **reject the paid attempt before generation**. Fail closed.
3. If the bounded cost exceeds `max_cost_per_request`, **reject the paid attempt before generation**. Fail closed.
4. If the bounded cost is within `max_cost_per_request` but the provider does **not** support a hard spending limit during generation, **reject the paid attempt before generation**. ALAN does not assume mid-generation spend limits.
5. Only if the bounded cost is within the maximum AND the provider supports hard spending limits (or the bounded cost is a verified upper bound) may the paid attempt proceed.

**If `max_cost_per_request` is null (no operator-imposed cap):**

- Paid inference still requires explicit authorization (Section 8.7).
- No cost cap is enforced, but unknown pricing still requires explicit warning.

#### Behavior when actual cost exceeds estimate

Provider usage is often returned only after generation completes. If the actual cost exceeds `max_cost_per_request` despite passing pre-request enforcement:
- The excess is logged and reported (redacted) in `AttemptRecord`.
- The generation is not retroactively stopped (the provider may not support mid-generation spend limits).
- This is a policy violation event; subsequent attempts in the same request are subject to revalidation.

#### Provider spending-limit limitation

- ALAN does not assume any provider enforces a hard spending limit during generation.
- If a provider cannot enforce a spending limit mid-generation, the actual cost may exceed `max_cost_per_request`. This limitation is documented; ALAN does not claim spending is guaranteed to remain below the configured maximum.
- Fail closed whenever the configured maximum cannot be verified before an attempt.

#### Maximum-cost authority invariant

- `PreparedRoutingDecision.max_cost` is the single authoritative maximum cost for the request, derived from `ami_state.json` `cost_policy.max_cost_per_request`.
- `AuthorizationGrant.max_cost` (if present) must satisfy `grant.max_cost <= decision.max_cost` whenever both are non-None. A grant must never increase the configured request maximum.
- If `decision.max_cost` is None and `grant.max_cost` is non-None, the grant is inconsistent with the policy and must be rejected (fail closed).
- If both are None, no operator-imposed cost cap applies, but authorization is still required for paid inference.

### 8.9 Authorization scope and lifecycle

- Authorization grants are **runtime-only, trace-ID-bound request state**.
- `AuthorizationGrant` is stored in `PreparedRoutingDecision.authorization`; it is NOT stored in `ami_state.json` (Section 5.17).
- `ami_state.json` `cost_policy` contains only: `max_cost_per_request`, `require_explicit_paid_auth`, `default_auth_scope`.
- Authorization scope is **`per_request` only**. `per_session` is not implemented in the initial AMI and is documented as future work only.
- Authorization is granted for the current request only.
- Authorization must be revalidated before every paid provider attempt, including retries and fallback.
- Revalidation checks:
  1. `grant.trace_id == current_request.trace_id` (mismatched → reject)
  2. `grant.expires_at > now` using the authoritative monotonic clock (expired → reject)
  3. Grant is not malformed (missing `expires_at`, unparseable, or future-dated → reject)
  4. `grant.max_cost <= decision.max_cost` when both non-None (inconsistent → reject)
  5. Grant scope is `per_request` (any other scope → reject)
- Mismatched, expired, missing, or malformed grants → reject.
- Authorization does not survive the request or restart.
- A new request requires fresh authorization.
- Authorization never transfers to another request.

### 8.10 Interaction of factors

- **Selection mode (exact/provider-only/automatic):** Determines candidate set before scoring. Exact model is a strict constraint; scoring cannot override it.
- **Hard constraints (privacy, capability, cost, local-only/cloud-only):** Applied before scoring; excluded models never appear in ranked list.
- **Priority:** Operator intent; primary scoring factor after preference.
- **Performance/latency:** Refinement after priority; measurement-availability-first comparison (Section 8.5); never overrides hard constraints.
- **Cost:** Penalty for unknown pricing; hard block if unauthorized or over max. Revalidated before every attempt.
- **Complexity:** Feeds category matching at slot 1; not a separate scoring slot.

### 8.10 Task classification

Planner produces `ModelCategory` (fast, reasoning, coding, vision, embedding, general) and complexity (small integer). These feed the `RoutingRequest`. No LLM used for routing decisions.

### 8.11 Hardware awareness

- Local models: measured Ollama tok/s as initial benchmark; CPU-only GT 730, Vega 7 iGPU, no usable CUDA.
- Cloud models: no hardware dependency; network latency considered via measured latency.
- Hardware load not directly measured; inferred from recent duration/toks_per_s.

### 8.12 Routing decision output

`RoutingDecision` with requested_model, actual_provider, actual_model, local, fallback, retry_count, attempts (per-request ledger), completion_event, explanation. Explanation is short and human-observable (no private chain-of-thought).

### 8.13 Diagram

```mermaid
flowchart TD
    A[RoutingRequest + SelectionMode] --> B[RoutingIntelligence.resolve_once()]
    B --> C1[Provider available?]
    C1 -->|No| D[Exclude candidate]
    C1 -->|Yes| C2[Circuit breaker OPEN?]
    C2 -->|Yes| D
    C2 -->|No| C3[Privacy: local_only / allow_remote?]
    C3 -->|Excluded| D
    C3 -->|OK| C4[Capability SUPPORTED?]
    C4 -->|No| D
    C4 -->|Yes| C5[Cost authorized (fail-closed)?]
    C5 -->|No| D
    C5 -->|Yes| C6[prefer / selection mode match?]
    C6 -->|No| D
    C6 -->|Yes| S[Score tuple slots 0-7]
    S --> T[Sort ascending]
    T --> U[PreparedRoutingDecision: ranked model-level candidates + winner]
    U --> V[router.complete() / stream() consume same decision]
    V --> W[Revalidate safety before each attempt]
    W --> X[RoutingDecision emitted]
```

### 8.14 Trade-offs

- Reusing existing `ModelRouter` scoring tuple extended to eight slots: minimal change, consistent with existing tests. Extended with capability filter, cost slot, and locality slot.
- Prepared routing decision consumed by both complete() and stream(): eliminates route()/complete() divergence; ensures requested vs actual consistency.
- Performance slot after priority: preserves operator intent as primary, uses measured data as refinement. Measurement-availability-first comparison prevents unbenchmarked models from winning by default.
- No LLM for routing: deterministic, auditable, no cost/auth exposure for routing decisions.
- Fail-closed cost authorization at eligibility AND before every attempt: prevents accidental paid inference even if state changes between resolution and execution.
- AuthorizationGrant replaces `cost_authorized: bool`: ties authorization to the request's trace_id with expiry, preventing cross-request authorization transfer and expired grant reuse.
- Maximum-cost authority: `PreparedRoutingDecision.max_cost` is the single authoritative maximum; grant `max_cost` must not exceed it; finite maximum requires conservative bounding before paid generation.
- Deep immutability: `ProviderCapability.provenance`, `ModelCapability.provenance`, `ModelProfile.suitability` use immutable tuples; `RoutingCandidate` and `PreparedRoutingDecision` contain only frozen snapshots.

---

## 9. Model selection and switching

### 9.1 Selection scopes (simultaneous storage)

| Scope | Persistence | Lifetime | Cleared by |
|---|---|---|---|
| Persistent | `ami_state.json` | Survives restart | Explicit user change via `clear_persistent()` or "use automatic selection" |
| Session | Memory only | Until desktop session ends or restart | Session end, restart, `clear_session()` |
| Temporary | Memory only | Bound to one request/trace ID | Automatic after that request completes or fails; `clear_temporary(trace_id)` |

All three scopes can be stored simultaneously. They are not mutually exclusive. Precedence determines which is effective at request time.

### 9.2 Precedence (corrected)

1. Explicit model instruction for the current request.
2. Active temporary selection (bound to current trace ID).
3. Active session selection.
4. Persistent user default.
5. Automatic ranked routing.

Persistent never overrides temporary. This corrects any ordering where persistent would dominate more specific instructions.

### 9.3 Three selection modes (distinct)

| Mode | Definition | Constraint strength |
|---|---|---|
| **Exact model selection** | `provider_id + model_id` must match exactly | Strict; unavailable means honest error, never substitute |
| **Provider-only selection** | Restrict candidates to `provider_id`; rank its usable models | Moderate; ranking applies within provider |
| **Automatic selection** | Rank all eligible candidates | None; pure scoring |

Scoring must not override an exact model request. If exact model is selected and available, that candidate is the only eligible candidate. If unavailable, return honest error — no substitution.

### 9.4 Natural-language commands

| Phrase | Scope | Mode | Action |
|---|---|---|---|
| "Use Qwen 2B for this answer" | Temporary | Exact model | Set temporary bound to current trace ID; auto-cleared after request |
| "Switch to Nemotron" | Session | Provider-only | Set session-level selection; memory only |
| "Make Qwen 2B my default model" | Persistent | Exact model | Write to `ami_state.json`; survives restart |
| "Use automatic model selection" / "Clear model selection" | All | Automatic | Return current request to automatic; clear temporary; does NOT delete persistent unless user explicitly asks |
| "Clear temporary selection" | Temporary | — | `clear_temporary(trace_id)` |
| "Clear session selection" | Session | — | `clear_session()` |
| "Clear persistent default" | Persistent | — | `clear_persistent()` (explicit user action only) |
| "Local only" | Constraint | — | Set `local_only=true` |
| "Cloud only" | Constraint | — | Set `cloud_only=true` |

### 9.5 Selection clearing operations (distinct)

- `clear_temporary(trace_id)`: Removes only the temporary selection for that trace ID. Does not affect session or persistent.
- `clear_session()`: Removes the session selection. Does not affect persistent.
- `clear_persistent()`: Removes the persistent default from `ami_state.json`. Only via explicit user action.
- `return_to_automatic(trace_id)`: Returns the current request to automatic routing mode without deleting any persistent preference. Clears temporary for that trace ID only.

Never delete a persistent preference unless the user explicitly requests that action (e.g., "clear persistent default" or "make automatic my default").

### 9.6 SelectionManager API (proposed)

```python
class SelectionManager:
    def active_selection(self, trace_id: str) -> SelectionEntry | None
    def set_temporary(self, trace_id: str, provider_id: str, model_id: str | None, mode: SelectionMode) -> None
    def set_session(self, provider_id: str, model_id: str | None, mode: SelectionMode) -> None
    def set_persistent(self, provider_id: str, model_id: str | None, mode: SelectionMode) -> None
    def clear_temporary(self, trace_id: str) -> None
    def clear_session(self) -> None
    def clear_persistent(self) -> None
    def return_to_automatic(self, trace_id: str) -> None
    def resolve_prefer(self, trace_id: str) -> str | None
    def resolve_mode(self, trace_id: str) -> SelectionMode
    def is_automatic(self, trace_id: str) -> bool
    def get_local_only(self) -> bool
    def get_cloud_only(self) -> bool
    def set_local_only(self, value: bool) -> None
    def set_cloud_only(self, value: bool) -> None
```

### 9.7 Diagram

```mermaid
flowchart TD
    A[User request with trace_id] --> B[Explicit model instruction?]
    B -->|Yes| C[Set temporary for this trace_id only]
    B -->|No| D[Active temporary for this trace_id?]
    D -->|Yes| E[Apply temporary]
    D -->|No| F[Active session selection?]
    F -->|Yes| G[Apply session]
    F -->|No| H[Persistent default?]
    H -->|Yes| I[Apply persistent]
    H -->|No| J[Automatic ranked routing]
    C --> K[RoutingDecision]
    E --> K
    G --> K
    I --> K
    J --> K
    K --> L[Clear temporary after request completes/fails]
    M[User: clear persistent] --> N[clear_persistent() only]
    O[User: return to automatic] --> P[return_to_automatic(trace_id); persistent kept]
```

### 9.8 Trade-offs

- Three scopes with simultaneous storage and corrected precedence: matches user intent ("for this answer" should not be overridden by persistent default).
- Temporary bound to trace ID and auto-cleared: prevents stale temporary selections from leaking across requests.
- Exact model preferred over provider-only: unambiguous identity; requires registry stable ID mapping.
- Alias resolution must be unambiguous: prevents silent wrong-model selection.
- Distinct clear operations prevent accidental deletion of persistent preferences.

---

## 10. Request execution lifecycle

### 10.1 Non-streaming (`Alan.ask()`)

```
1. NeonHandler receives /api/chat {text}
2. tools_disallowed(text) → allowed_tools (frozenset() if no-tools)
3. ModelIntentResolver checks for model-management intent with disambiguation:
   - If matched: handle deterministically via SelectionManager / cost policy
   - Ordinary conversation mentioning model names does NOT trigger model-management action
   - Must NOT invoke VibeCoder, browser search, filesystem tools, or provider setup
   - Return structured reply without planner
4. If not a model-management intent: Alan.ask(text, allowed_tools)
5. Orchestrator.run():
   a. Planner classifies → category, complexity
   b. SelectionManager.resolve_prefer(trace_id) → prefer value
   c. SelectionManager.resolve_mode(trace_id) → selection mode
   d. CostAuthorization.evaluate() → authorization grant (request-scoped, trace-ID-bound, expiry-bound)
   e. RoutingIntelligence.resolve_once():
      - Builds RoutingRequest(category, complexity, local_only, allow_remote, prefer, mode, max_cost, trace_id)
      - Eligibility filter (availability, breaker, privacy, capability, cost/auth fail-closed, prefer/mode)
      - Score and rank (deterministic, eight slots with measurement-availability-first)
      - Produces immutable PreparedRoutingDecision with model-level candidates (exactly once)
   f. router.complete(prepared_decision):
      - Consumes the same PreparedRoutingDecision; no recomputation
      - Before each attempt: revalidate provider health and cost authorization (fail-closed, request-scoped, expiry-checked)
      - candidates = prepared_decision.eligible_candidates[:max_attempts]
      - Loop _try_provider() with retries/backoff
      - Returns (reply, actual_provider, meta: retry_count, fallback, attempts, trace_id)
   g. Router emits ONE authoritative MODEL_COMPLETED event
   h. On failure: MODEL_COMPLETION_FAILED with last attempted provider/model
   i. Orchestrator does NOT emit duplicate MODEL_COMPLETED
6. Alan.populates last_response_meta with actual identity from router meta
7. PerformanceTracker records PerfRecord (load_time, duration, tokens, toks_per_s)
8. SelectionManager.clear_temporary(trace_id) — clears temporary selection after request
9. Return reply + metadata to NeonHandler
10. NeonHandler returns JSON {reply, provider, model, local, retry_count, fallback, trace_id}
```

### 10.2 Streaming (`Alan.stream()`)

```
1. Same eligibility and winner resolution as non-streaming (steps 1-3 above)
2. Same PreparedRoutingDecision consumed by router.stream() — no recomputation
3. Before first chunk: revalidate provider health and cost authorization (fail-closed, request-scoped, expiry-checked)
4. Obtain stream iterator from winning candidate
5. Retries only before first chunk; after first chunk, no failover
6. On pre-chunk failure: fallback to next eligible candidate supported
7. On post-chunk failure: preserve partial output, report failure accurately, no silent restart
8. Stream metadata finalized: provider, model, local, retry_count, fallback, trace_id, ttft, toks_per_s
9. Exactly one MODEL_COMPLETED event per request (router authoritative)
10. On cancellation: MODEL_CANCELLED event; partial output preserved
11. SelectionManager.clear_temporary(trace_id) — clears temporary after stream ends/fails
```

### 10.3 Event ownership and behavior

| Event | Owner | Emitted when |
|---|---|---|
| `MODEL_STARTED` | Router | Provider attempt begins |
| `MODEL_ROUTED` | Router | Winner selected from PreparedRoutingDecision |
| `MODEL_COMPLETED` | Router (authoritative, once per request) | Successful completion |
| `MODEL_COMPLETION_FAILED` | Router | All candidates exhausted |
| `MODEL_FAILED` | Router | Individual provider attempt fatal error |
| `MODEL_CANCELLED` | Router | Stream cancelled by user/system |

- The router is the authoritative owner of `MODEL_COMPLETED` and all provider-attempt events.
- The orchestrator must NOT emit duplicate completion events. It may log or observe but not re-emit.
- Success: `MODEL_COMPLETED` with actual provider/model identity.
- Failure: `MODEL_COMPLETION_FAILED` with last attempted provider/model + requested model (if any).
- Cancellation: `MODEL_CANCELLED` with partial output preserved; no silent model mix.
- Partial stream: failure after first chunk preserves partial output; reports failure accurately; metadata finalized with what was achieved.

### 10.4 Failure handling

| Failure | Behavior |
|---|---|
| Provider unavailable | Exclude from eligibility; try next candidate |
| Transient error | Retry with backoff (up to max_attempts) |
| Fatal error | Move to next candidate; record attempt |
| All candidates exhausted | NoModelAvailable → honest error; no silent fallback |
| Stream failure after first chunk | Preserve partial output; report failure; document limitation |
| Requested model unavailable | Explain; do not substitute |
| Corrupt ami_state.json | Rebuild from existing config; empty performance/health/selection/cost_policy |
| Cost unauthorized | Refuse paid inference; honest error; offer free/local alternatives |
| Cost revalidation failure mid-request | Stop attempts; honest error; no silent paid inference |
| Authorization grant expired before attempt | Stop attempts; honest error; no silent paid inference |

### 10.5 Execution lifecycle diagram

```mermaid
sequenceDiagram
    participant U as User
    participant N as NeonHandler
    participant M as ModelIntentResolver
    participant C as CostAuthorization
    participant A as Alan.ask/stream
    participant O as Orchestrator
    participant R as RoutingIntelligence
    participant X as ModelRouter
    participant P as llm.Provider
    participant T as PerformanceTracker
    participant S as SelectionManager

    U->>N: /api/chat {text}
    N->>M: check model-management intent (with disambiguation)
    alt intent matched
        M-->>N: deterministic reply (no planner, no VibeCoder, no browser, no filesystem, no provider-setup)
    else not matched
        N->>C: evaluate cost policy
        C-->>N: authorization grant (request-scoped, trace-ID-bound, expiry-bound)
        N->>A: ask(text, allowed_tools, trace_id)
        A->>O: run()
        O->>Planner: category, complexity
        O->>S: resolve_prefer(trace_id), resolve_mode(trace_id), local_only, cloud_only
        O->>R: resolve_once(routing)
        R->>R: eligibility + deterministic score (8 slots) + rank
        R-->>O: PreparedRoutingDecision (immutable, exactly once, model-level candidates)
        O->>X: complete(prepared_decision) or stream(prepared_decision)
        X->>X: revalidate health + cost auth before each attempt (request-scoped, expiry-checked)
        X->>P: try provider(s) with retries
        P-->>X: reply / stream
        X-->>O: (reply, actual_provider, meta)
        X->>X: emit MODEL_COMPLETED (once, authoritative)
        O-->>O: no duplicate MODEL_COMPLETED
        O->>T: record PerfRecord
        O->>S: clear_temporary(trace_id)
        A-->>A: last_response_meta = actual identity
        A-->>N: reply + meta
        N-->>U: JSON {reply, provider, model, local, retry_count, fallback, trace_id}
    end
```

### 10.6 Trade-offs

- Resolve once per request: prevents route()/complete() divergence; ensures requested vs actual consistency.
- One authoritative MODEL_COMPLETED: router is authoritative; removes duplicate event confusion.
- Streaming uses ranked routing: consistent identity between ask and stream; small behavioral change from providers[0].
- Per-request attempt ledger: fixes cumulative-attempts bug; attempts cleared per request.
- Temporary bound to trace ID and auto-cleared: prevents stale selections.
- Fail-closed revalidation before each attempt: prevents paid inference if authorization lapses or expires between resolution and execution.

---

## 11. Requested versus actual model identity

### 11.1 Problem (from audit)

Today the model the user asked for (`orchestrator.py:399`) is not recorded separately from the model that executed (`router.complete()` at `:503`). Failure events use `router.attempts[-1]` (last attempted), not the requested model. `attempts` is cumulative across requests.

### 11.2 Solution

- `RequestedModelRef`: provider ID and/or model ID the user requested (from SelectionManager `prefer`/mode or explicit instruction).
- `ActualModelRef`: provider.name and provider.model from the provider/candidate that actually executed.
- Both recorded in `RoutingDecision` and `AgentResult.artifacts`.
- `last_response_meta` populated from actual identity only.
- On failure: `MODEL_COMPLETION_FAILED` includes both requested (if any) and last attempted.

### 11.3 Metadata structure

```python
@dataclass(frozen=True)
class ModelRef:
    provider_id: str
    model_id: str | None  # None = provider-only selection

@dataclass(frozen=True)
class IdentityMeta:
    requested: ModelRef | None
    actual_provider: str
    actual_model: str
    local: bool
    fallback: bool
    retry_count: int
    trace_id: str
```

### 11.4 Rules

- The model reported to the user comes from execution record, not from the model's own response.
- Never claim requested model was used unless execution metadata confirms it.
- Streaming and non-streaming use the same identity recording.

---

## 12. Streaming behavior

### 12.1 Changes from current

| Aspect | Current | AMI target |
|---|---|---|
| Provider/candidate selection | `providers[0]` (registration order) | Ranked winner (same as ask) |
| Metadata | None via last_response_meta | Full identity meta |
| Failover after first chunk | Not supported (documented) | Not supported (preserved); partial output kept |
| TTFT/throughput | Not measured | Measured when reliable |
| Attempt ledger | Cumulative | Per-request |
| Eligibility resolution | Recomputed in stream() | Same PreparedRoutingDecision as ask() |

### 12.2 Failure behavior

- Before first chunk: fallback to next eligible candidate when safe.
- After first chunk: no silent restart or model mixing; partial output preserved; failure reported accurately.
- Limitation documented in UI and spec.

### 12.3 Cancellation

- User/system can cancel a stream.
- `MODEL_CANCELLED` event emitted.
- Partial output preserved and returned.
- No model switching after cancellation; the same provider/model is reported.

### 12.4 Metadata finalization

- Streaming metadata finalized when stream ends (success, failure, or cancellation).
- Fields: provider, model, local, retry_count, fallback, trace_id, ttft, toks_per_s, chunks_emitted.
- ttft measured only when first chunk successfully yielded.
- toks_per_s computed from completion_tokens / generation_duration_s when both available.

### 12.5 TTFT measurement

Time-to-first-token measured from stream start to first chunk yielded. Only recorded when reliable (not on fallback mid-stream, not on cancellation before first chunk).

---

## 13. Performance intelligence

### 13.1 Time separation

Three distinct time measurements:

| Metric | Definition | When measured |
|---|---|---|
| model-loading time | Time to initialize provider/model before first token | Per attempt, before generation |
| TTFT (time-to-first-token) | Time from stream start to first chunk yielded | Streaming only, first chunk |
| generation duration | Time from first chunk to stream end (or complete() return) | Per successful generation |

### 13.2 Exact tokens-per-second calculation

```
toks_per_s = completion_tokens / generation_duration_s
```

- Computed only when both `completion_tokens` and `generation_duration_s` are available and `generation_duration_s > 0`.
- Otherwise `toks_per_s` is None (not estimated).
- For non-streaming: generation_duration_s = total completion time.
- For streaming: generation_duration_s = time from first chunk to last chunk.

### 13.3 Unreliable measurement exclusion

A measurement is excluded from moving averages when:
- `toks_per_s` is None (missing tokens or duration).
- `duration_s` is 0 or negative (clock anomaly).
- The attempt resulted in fallback or error (partial generation not representative).
- TTFT measured on a fallback-after-first-chunk scenario (unreliable).

### 13.4 Unbenchmarked model handling in scoring

- Candidates with no measurements are handled by the measurement-availability-first comparison (Section 8.5).
- Unbenchmarked models are **not** favored over measured models.
- Performance remains subordinate to operator priority (slot 2) and hard constraints (slots 0, 1 via capability).
- A measured model with lower toks_per_s but higher priority can still outrank an unbenchmarked model.

### 13.5 Metrics collected

| Metric | Definition | Source |
|---|---|---|
| load_time_s | Time to initialize provider/model | Router attempt record |
| ttft_s | Time to first token (streaming) | Stream iterator |
| duration_s | Total generation time | Router attempt record |
| prompt_tokens | Input token count | Provider (if available) |
| completion_tokens | Output token count | Provider (if available) |
| toks_per_s | completion_tokens / duration_s | Computed (Section 13.2) |
| retries | Retry count within request | Attempt ledger |
| fallbacks | Whether fallback occurred | Router meta |
| provider_error | Provider error message (redacted) | Attempt record |
| task_category | Planner category | Orchestrator |
| feedback | User thumbs up/down | UI (optional) |

### 13.6 Moving averages

- Per (provider, model, task_category): moving average of toks_per_s, ttft_s, duration_s, load_time_s.
- Fixed window of last N measurements (recommended N=50).
- Unreliable measurements excluded before averaging.
- No secrets in metrics.

### 13.7 Initial benchmark data (measured observations, not guarantees)

| Model | toks_per_s | load_time_s | Notes |
|---|---|---|---|
| qwen3.5:0.8b | 30–38 | ~1.5 | CPU-only, Ollama |
| qwen3.5:2b-q4_K_M | 20–25 | ~2.0 | CPU-only |
| qwen3.5:4b | 9.6 | ~3.0 | CPU-only |
| qwen3.5:9b | 6.4 | ~5.0 | CPU-only |

These are seeded into `ami_state.json` performance section as initial measurements. Updated over time via measured requests. Never treated as permanent guarantees.

### 13.8 Use in routing

- Performance is slot 3 and latency slot 4 in the scoring tuple (after priority).
- Higher toks_per_s and lower latency improve rank, but never override hard constraints (privacy, capability, cost/auth).
- Speed does not imply accuracy; quality is not scored by performance metrics alone.
- Unbenchmarked models are handled by measurement-availability-first comparison, not favorable scoring.

### 13.9 Diagram

```mermaid
flowchart TD
    A[Request completes] --> B[Record PerfRecord with load_time, ttft, duration, tokens]
    B --> C{Measurement reliable?}
    C -->|No| D[Exclude from moving average]
    C -->|Yes| E[Aggregate moving average per provider/model/category]
    E --> F[Used as scoring slots 3-4 in routing]
    F --> G[Hard constraints still override]
    G --> H[Unbenchmarked models handled by measurement-availability-first comparison]
    H --> I[UI displays measured speed as observation]
    I --> J[Label: "measured, not guaranteed"]
```

### 13.10 Trade-offs

- Moving averages smooth transient spikes but may lag sudden degradation. Acceptable for routing hints; not used for hard guarantees.
- Token counts depend on provider reporting; when unavailable, fields are None (not estimated).
- TTFT only for streaming; non-streaming uses total duration as proxy.
- Measurement-availability-first comparison avoids unintentionally favoring unbenchmarked models over measured models.

---

## 14. Model management UI

### 14.1 Location

`src\alan\desktop\resources\neon\index.html` — additive controls only; preserve existing visual design.

### 14.2 Model view (active model)

- Active model/provider name with local/cloud badge, locality, selection scope, selection mode.
- Whether automatic routing is active.
- Last check time and health status.

### 14.3 Model list

- Available models grouped by provider.
- Each row: model ID, family, locality, context/output limits, capabilities (tool/vision/audio/reasoning/streaming/structured output with UNKNOWN shown as "unknown"), availability status, estimated/measured speed.
- Discovered catalogue entries shown separately from configured/verified/unavailable/retired.

### 14.4 Controls

- Select exact model (opens provider grouping + model picker).
- Select provider-only (restrict to provider, rank its models).
- Set as default (persistent) / set for session / use for this request (temporary).
- Clear temporary / clear session / clear persistent / return to automatic.
- Local-only toggle / cloud-only toggle (persisted in selection state).
- Refresh (re-check availability, read-only catalogue GET).
- Details drill-down (capabilities, provenance, measured perf, last check).
- Compare (side-by-side two models).
- History (recent selections and routing decisions).

### 14.5 Security

- Never show API keys or key fragments.
- Show `has_key` boolean per provider (existing behavior preserved).
- Credential management remains in existing settings/providers UI (unchanged).

### 14.6 Diagram

```mermaid
flowchart TD
    A[Model view] --> B[Active model + scope + mode + locality]
    A --> C[Model list grouped by provider]
    C --> D[Capabilities + health + speed + status]
    B --> E[Controls: select exact/select provider/set default/set session/use for this request/clear temporary/clear session/clear persistent/return to automatic/local-only/cloud-only/refresh/details/compare/history]
    D --> F[No keys or key fragments shown]
```

---

## 15. Natural-language intent handling

### 15.1 ModelIntentResolver (proposed)

File: `src\alan\core\model_intent_resolver.py`

Recognizes only explicit model-management command patterns:

| Pattern | Intent | Scope | Mode |
|---|---|---|---|
| `use <model>` / `use <provider>` | select_model | temporary | exact_model / provider_only |
| `switch to <model>` / `switch to <provider>` | select_model | session | exact_model / provider_only |
| `make <model> my default` | set_default | persistent | exact_model |
| `use automatic model selection` / `clear model selection` | clear_selection | all | automatic |
| `clear temporary selection` | clear_temporary | temporary | — |
| `clear session selection` | clear_session | session | — |
| `clear persistent default` | clear_persistent | persistent | — |
| `local only` | set_constraint | local_only=true | — |
| `cloud only` | set_constraint | cloud_only=true | — |
| `show models` / `model list` | list_models | read-only | — |
| `model details <model>` | model_details | read-only | — |
| `refresh models` | refresh_models | read-only | — |
| `compare <model1> <model2>` | compare_models | read-only | — |
| `model history` | model_history | read-only | — |

### 15.2 Disambiguation from ordinary conversation

Ordinary conversation mentioning model names does NOT trigger model-management action. Examples that should NOT trigger:

- "I like Qwen better than Nemotron."
- "Compare Qwen to Nemotron in my essay." (unless matches `compare <m1> <m2>` pattern with exactly two model names)
- "What model are you using?" (read-only query, not a selection command)
- "Can you use a reasoning model?" (vague, no specific model named; falls to planner)

Trigger requires an explicit command verb (`use`, `switch to`, `make ... my default`, `clear`, `local only`, `cloud only`) followed by a resolvable model/provider identifier.

### 15.3 Constraints

- Must NOT invoke VibeCoder, browser search, filesystem tools, or provider setup.
- Validated registry lookups, not only model-generated JSON.
- If a phrase matches both a model-management intent and an existing Alan intent, model-management intent takes precedence only for explicit model-command patterns.
- Unknown phrases fall through to normal planner routing.
- Ambiguous model name → honest error, list candidates, no silent substitution.

### 15.4 Conflict resolution

| Situation | Resolution |
|---|---|
| "use Qwen" + planner would code-route | Model-management intent wins (explicit model instruction) |
| "switch to X" + no-tools restriction | Still allowed (model selection is not a tool) |
| Ambiguous model name | Honest error, list candidates, no silent substitution |
| Requested model unavailable | Explain, offer alternatives, no silent fallback |
| Ordinary text mentioning model names | Falls through to planner; no model-management action |

---

## 16. Security and privacy boundaries

### 16.1 Credential handling

- AMI state stores only `credential_env_name` (env-var reference), never values, fragments, prefixes, suffixes, or hashes.
- `config/.env` is never read by AMI for values; only presence/status via existing `get_api_key()`.
- `ami_state.json` contains no credential material.

### 16.2 Secret redaction

- Existing `redact()` in `interfaces/types.py` covers known env names, key-shaped tokens, and header-like patterns.
- Gap: derived custom-provider env names not in `_SECRET_ENV_NAMES`. This is a separate security workstream (Section 17).
- AMI metadata (RoutingDecision, PerfRecord, attempt records) excludes all secret material.
- Error strings in metadata are redacted.

### 16.3 Local/cloud restrictions

- `local_only` is a hard filter: remote models never considered when set. Provider UNKNOWN and model UNKNOWN both fail closed for local-only requests.
- `cloud_only` (user preference): local models excluded when set.
- Private requests (memory-touching) stay local regardless of priority (existing behavior preserved).

### 16.4 Data retention

- `ami_state.json`: performance, health, capability overrides, locality overrides, selection preferences (persistent only), cost policy. No credentials.
- Event log (`desktop-events.jsonl`): existing redaction preserved; model events include trace_id but no secrets.
- Performance metrics: no secrets; token counts are counts, not content.

### 16.5 Separate security workstream (not part of AMI implementation)

- Migrate inline `api_key` in `custom_providers.json:17-22` to `.env` via `save_custom_providers()`.
- Add derived custom-provider env names to `_SECRET_ENV_NAMES` in `interfaces/types.py`.
- These are planned explicitly but not implemented as part of AMI.

---

## 17. Provider credential migration dependency

### 17.1 Status

The provider credential architecture report and migration report are **missing**. Migration is **not complete**.

### 17.2 Known items requiring migration

1. `config/custom_providers.json:17-22`: one inline `api_key` literal must be migrated to `.env` under the derived env name (`ALAN_CUSTOM_PROVIDER_<sha256(name)[:20].upper()>_API_KEY`).
2. `interfaces/types.py:341-352`: `_SECRET_ENV_NAMES` omits derived custom-provider env names; redaction branch misses the derived-name form.
3. Existing test asserts every `config.API_KEY_ENV` name is covered by redaction; derived names are not in `API_KEY_ENV`.

### 17.3 Relationship to AMI

- AMI depends on the credential migration only insofar as AMI registries read `credential_env_name` references (not values).
- AMI does not perform the migration; it is a separate workstream.
- AMI design is compatible: `ProviderProfile.credential_env_name` accepts any env-var name, including derived custom-provider names once they exist.
- AMI will not read `.env` values; only env-var names flow through AMI.

### 17.4 Migration acceptance (separate workstream)

- Inline key removed from `custom_providers.json`.
- Key stored in `.env` under derived env name.
- Derived env names added to `_SECRET_ENV_NAMES`.
- Redaction tests pass for derived names.
- No credential values exposed in any output.

---

## 18. Failure modes and recovery

| Failure | Detection | Recovery / User-facing behavior |
|---|---|---|
| Provider unavailable | `provider.available()` false | Exclude from eligibility; try next candidate; honest error if none |
| Model removed from registry | `ModelProfile` not found | Explain model not available; offer alternatives |
| Invalid selection | Unrecognized model/provider ID | Honest error; list valid options; no silent substitution |
| Corrupt `ami_state.json` | JSON parse error / schema validation fail | Rebuild from existing config; empty performance/health/selection/cost_policy; log warning |
| Network failure | Provider `chat()`/`stream()` exception | Retry with backoff; failover; record provider_error |
| Timeout | `max_latency_ms` or socket timeout | Treat as transient; retry; failover if exhausted |
| Streaming failure after first chunk | Exception after first yield | Preserve partial output; report failure; no silent model mix |
| Fallback exhaustion | All candidates exhausted | `NoModelAvailable`; honest error; no silent fallback |
| Requested model unavailable | Selection target not in verified set | Explain; offer available alternatives; do not substitute |
| Credential missing | `available()` false due to key missing | Show `has_key=false`; guide user to settings; no key values in UI |
| Cost unauthorized | CostAuthorization check fails | Refuse paid inference; honest error; offer free/local alternatives |
| Cost revalidation failure mid-request | Authorization lapse between resolution and attempt | Stop attempts; honest error; no silent paid inference |
| Authorization grant expired before attempt | `grant.expires_at <= now` | Stop attempts; honest error; no silent paid inference |
| Stream cancelled | User/system cancellation | `MODEL_CANCELLED`; partial output preserved; no model mix |

### 18.1 Recovery diagram

```mermaid
flowchart TD
    A[Failure occurs] --> B{Type?}
    B -->|Provider unavailable| C[Exclude; try next]
    B -->|Transient error| D[Retry with backoff]
    B -->|Fatal error| E[Next candidate]
    B -->|Stream post-chunk| F[Preserve partial; report]
    B -->|Stream cancelled| G[MODEL_CANCELLED; preserve partial]
    B -->|All exhausted| H[NoModelAvailable; honest error]
    B -->|Corrupt state| I[Rebuild from config]
    B -->|Cost unauthorized| J[Refuse paid; offer free/local]
    B -->|Cost revalidation failure| K[Stop attempts; honest error]
    B -->|Grant expired| L[Stop attempts; honest error]
    C -->|Success| M[Return reply + metadata]
    D -->|Success| M
    D -->|Exhausted| E
    E -->|Success| M
    E -->|Exhausted| H
    F --> N[Return partial + failure report]
    G --> O[Return partial + cancellation notice]
    H --> P[User-facing error with alternatives]
    I --> Q[Continue with empty AMI state]
    J --> R[Honest error; no paid inference]
    K --> S[Honest error; no silent paid inference]
    L --> T[Honest error; no silent paid inference]
```

---

## 19. Migration and rollout plan

### 19.1 Phases

| Phase | Work | Compatibility | Rollback |
|---|---|---|---|
| 1 | Create `provider_registry.py`, `model_registry.py`, `capability_manager.py`, `selection_manager.py`, `routing_intelligence.py`, `performance_tracker.py`, `model_intent_resolver.py`, `cost_authorization.py`, `ami_state.json` schema | Additive; existing config/runtime untouched | Delete new files; `ami_state.json` is gitignored |
| 2 | Wire `RoutingIntelligence` into `Orchestrator.run()` and `Alan.stream()`; resolve once per request; requested vs actual identity; single `MODEL_COMPLETED` | Behavioral change: streaming now uses ranked routing; `router.complete()`/`stream()` accept `PreparedRoutingDecision` | Revert wiring to existing `router.complete()` / `providers[0]` |
| 3 | UI controls in `index.html`: model list, selection, scope, mode, capabilities, health, performance, controls | Additive to existing UI | Revert `index.html` (git-tracked) |
| 4 | Natural-language `ModelIntentResolver`; deterministic model commands with disambiguation | Additive; falls through to planner for non-model phrases | Remove resolver call; planner unchanged |
| 5 | 25 regression tests; run targeted + full suite; fix regressions | Additive tests | N/A (tests only) |
| 6 | Live Windows verification: startup, registry, Ollama detection, identity, switching, routing, restrictions, fallback metadata, perf records, UI, no secret exposure | Read-only verification | N/A |

### 19.2 Backward compatibility

- Existing `config.py`, `settings.toml`, `custom_providers.json`, `runtime.build_router()`, `ModelRouter` remain authoritative and unchanged in behavior.
- `Router.eligible()`/`route()`/`complete()`/`stream()` signatures extended with optional `PreparedRoutingDecision` parameter; legacy `RoutingRequest` calls continue to work via internal prepared-decision construction.
- `Alan.ask()` and `Alan.stream()` signatures unchanged.
- No existing tests should break; AMI tests are additive.

### 19.3 Rollback

- Phase 1–2: Remove new module imports; `ami_state.json` is gitignored and can be deleted.
- Phase 3: `index.html` is tracked; revert file content (no git reset/checkout/clean/revert/commit/push per constraints).
- Phase 4: Remove `ModelIntentResolver` call from `NeonHandler`.
- No git reset/checkout/clean/revert/commit/push per project constraints.

### 19.4 Acceptance criteria (per phase)

- Phase 1: Registries construct from existing config without error; no credential values in `ami_state.json`.
- Phase 2: `ask()` and `stream()` use same ranked winner; `last_response_meta` has actual identity; one `MODEL_COMPLETED` per request; router owns completion events; prepared decision model-level candidates.
- Phase 3: UI displays active model, scope, mode, locality, capabilities, health; no keys shown.
- Phase 4: Model commands handled deterministically; ordinary conversation not triggered; no VibeCoder/browser/filesystem/provider-setup invocation.
- Phase 5: 25 regression tests pass; mocks for external providers; no paid inference.
- Phase 6: Live Windows verification passes; no secret exposure in logs/UI.

---

## 20. Testing strategy

### 20.1 Test plan: 25 total AMI regression tests

The 25 tests are not 25 separate files; they are 25 test functions distributed across categories with intentional overlap (a single test can verify multiple requirements). Categories and counts:

| Category | Test count | Purpose |
|---|---|---|
| Unit — registries & capabilities | 5 | ProviderRegistry/ModelRegistry construction, tri-state defaults, operator overrides, locality tri-state, deep immutability |
| Unit — selection & precedence | 4 | Explicit > temporary > session > persistent > automatic; temporary auto-clear; scope simultaneous storage; three selection modes |
| Unit — routing & scoring | 4 | Deterministic scoring tuple (8 slots), eligibility filters, cost authorization fail-closed, measurement-availability-first comparison |
| Integration — execution & identity | 4 | `ask()`/`stream()` ranked routing parity, requested vs actual identity, one `MODEL_COMPLETED`, per-request attempts |
| Integration — streaming | 3 | Ranked streaming, TTFT measurement, post-chunk failure / cancellation / partial output |
| Security | 3 | No credentials in `ami_state.json`/metadata, redaction of derived env names, `has_key` boolean only |
| UI | 2 | Model panel renders scope/mode/locality/capabilities; no key display |

Total: 25 test functions. Overlap is intentional: e.g., the streaming ranked-routing test also verifies identity metadata and one completion event.

### 20.2 Mock rules

- External providers (Groq, OpenAI, Anthropic, OpenRouter, NVIDIA) mocked; no real API calls.
- No paid inference in any test.
- Ollama catalogue checks: read-only `GET /api/tags` only; no inference.

### 20.3 Key test scenarios (mapped to 25 tests)

1. Registry builds from `config.PROVIDER_NAMES` + custom providers.
2. ModelProfile defaults all capabilities to UNKNOWN.
3. Operator override changes capability state.
4. Locality tri-state: LOCAL/REMOTE/UNKNOWN; UNKNOWN not treated as local.
5. Selection precedence: explicit > temporary > session > persistent > automatic.
6. Persistent does not override temporary.
7. All three scopes stored simultaneously.
8. Temporary auto-cleared after request (trace ID bound).
9. Exact model selection strict: unavailable → honest error, no substitution.
10. Provider-only selection: restrict to provider, rank its usable models.
11. Automatic selection: rank all eligible candidates.
12. `ask()` and `stream()` use same ranked winner.
13. `last_response_meta` has actual provider/model/local/retry_count/fallback/trace_id.
14. One `MODEL_COMPLETED` per request (router authoritative, no orchestrator duplicate).
15. Per-request attempt ledger (not cumulative).
16. `local_only` excludes remote and UNKNOWN locality providers.
17. UNKNOWN capability not selected for required capability task.
18. Streaming fallback before first chunk; no failover after first chunk.
19. No credential values in `ami_state.json` or metadata.
20. `has_key` boolean only in UI/API.
21. Retired model (nvidia-gpt-oss) marked unavailable.
22. Corrupt `ami_state.json` rebuilt safely.
23. `ModelIntentResolver` recognizes explicit commands; ordinary conversation mentioning model names does not trigger action.
24. Measurement-availability-first scoring: unbenchmarked models do not win merely because they lack measurements.
25. Cost authorization: unknown pricing refused without explicit auth; unknown price + auth + finite max → reject; unknown price + auth + no max → allow with warning; known price exceeding max → reject; max cost per request enforced; fail-closed before every attempt including retries/fallback; authorization grant trace_id must match request trace_id; expired grant rejected; grant max_cost must not exceed decision max_cost.

### 20.4 Live Windows verification (manual, read-only)

- Startup: AMI registries load; `ami_state.json` created if missing.
- Registry: 12 registered backends match runtime; no duplicates.
- Ollama detection: `/api/tags` reachable; 5 installed models listed.
- Identity: `/api/chat` returns provider/model/local/retry_count/fallback/trace_id.
- Switching: "use model X" changes subsequent response model.
- Routing: local-only returns only Ollama; automatic picks ranked winner.
- Restrictions: cost/auth policies respected; no paid calls.
- Fallback metadata: retry_count and fallback accurate on simulated provider failure.
- Performance records: TTFT/toks_per_s recorded; labeled as measured.
- UI: model panel shows active model, scope, mode, locality, capabilities; no keys.
- No secret exposure: logs/UI contain no API key values or fragments.

---

## 21. Open decisions and assumptions

### Confirmed decisions (from user Group 1 answers + Revision 2 + Revision 3 + Revision 4 + Revision 5 + Revision 6 corrections)

- Q1: `config/ami_state.json`, gitignored, supplementary only, versioned, validated, rebuildable. **CONFIRMED.**
- Q2: Both provider-only and exact model selection; exact model preferred; unavailable → honest error. **CONFIRMED.**
- Q3: Three scopes; precedence explicit > temporary > session > persistent > automatic. **CONFIRMED.**
- Q4: Streaming uses ranked routing + full metadata; TTFT/throughput measured; no failover after first chunk. **CONFIRMED.**
- Q5: UNKNOWN default; operator override file; SUPPORTED/UNSUPPORTED/UNKNOWN; provenance recorded. **CONFIRMED.**
- Router owns `MODEL_COMPLETED` (single emission per request); orchestrator does not duplicate. **CONFIRMED.**
- Per-request attempt ledger (not cumulative). **CONFIRMED.**
- Eligibility resolved exactly once per request via immutable `PreparedRoutingDecision`; `router.complete()`/`stream()` consume it. **CONFIRMED.**
- `prefer` value type: both provider-only and exact model selection confirmed; exact model preferred. **CONFIRMED.**
- `ami_state.json` location: `config/`. **CONFIRMED.**
- `MODEL_COMPLETED` authority: router. **CONFIRMED.**
- Per-request attempt ledger: confirmed. **CONFIRMED.**
- Deep immutability: `ProviderCapability.provenance`, `ModelCapability.provenance`, `ModelProfile.suitability` use immutable tuples. **CONFIRMED.**
- Measurement-availability-first scoring: unbenchmarked models cannot win merely because they lack measurements. **CONFIRMED.**
- Fail-closed cost authorization decision table with unknown-pricing rules. **CONFIRMED.**
- Authorization request-scoped (runtime-only, trace-ID-bound); not stored in `ami_state.json`; `AuthorizationGrant` replaces `cost_authorized: bool`. **CONFIRMED.**
- Authorization scope is `per_request` only. `per_session` is not implemented in initial AMI; documented as future work only. **CONFIRMED.**
- Authorization expiry (`expires_at`) with monotonic clock; expired/malformed/future-dated grants rejected. **CONFIRMED.**
- Maximum-cost authority: `PreparedRoutingDecision.max_cost` is single authoritative maximum; grant `max_cost` must not exceed it; finite maximum requires conservative bounding before paid generation. **CONFIRMED.**

### Unresolved decisions (options + recommendation)

| Decision | Options | Recommendation | Trade-off |
|---|---|---|---|
| Performance window size | Fixed N vs time-based | Fixed N (last 50 measurements) | Simpler; time-based more accurate but complex |
| Streaming TTFT on fallback | Measure vs skip | Measure only on successful first-chunk stream | Accurate when available; skipped on fallback |
| `max_cost_per_request` default | Null vs operator-defined default | Null initially; operator sets after cost policy review | Safe default; requires operator configuration |
| Cost auth scope | Per-request vs per-session | Per-request (default); per-session documented as future work only | Safer; session-level requires explicit opt-in and is out of scope for initial AMI |

### Assumptions

- Existing `ModelRouter` circuit breaker and retry logic are correct and reused unchanged.
- `reload_router()` can be extended to also rebuild AMI registries.
- `NeonHandler` can call `ModelIntentResolver` before planner without breaking existing flows.
- `index.html` is the only model panel UI (Tk surfaces not audited for model controls).

---

## 22. Acceptance criteria

Before AMI implementation is considered complete:

1. **No parallel architecture:** No new provider registry, model list, or router independent of `config.py`/`runtime.build_router()`/`ModelRouter`.
2. **Existing objects authoritative:** `config.py`, `settings.toml`, `custom_providers.json` unchanged as sources of truth.
3. **Registries wrap existing config:** `ProviderRegistry` and `ModelRegistry` construct from existing sources at runtime.
4. **Single routing resolution:** Eligibility and ranked model-level candidates resolved exactly once per request via immutable `PreparedRoutingDecision`; `router.complete()` and `router.stream()` consume it without recomputation.
5. **Event ownership:** Router is authoritative owner of `MODEL_COMPLETED` and provider-attempt events; exactly one `MODEL_COMPLETED` per request; orchestrator does not duplicate.
6. **Unknown capability rule:** All model capabilities default to UNKNOWN; never inferred from model name.
7. **Selection precedence:** Explicit > temporary > session > persistent > automatic; persistent never overrides temporary.
8. **Selection persistence:** Persistent in `ami_state.json`; session memory-only; temporary trace-ID bound and auto-cleared; session/temporary never persisted.
9. **Three selection modes:** Exact model (strict constraint), provider-only (restrict + rank), automatic (rank all); scoring never overrides exact model request.
10. **Exact model selection:** Provider ID + model ID preferred; unavailable → honest error, no substitution.
11. **Streaming parity:** `stream()` uses same ranked routing as `ask()`; full identity metadata.
12. **Identity separation:** Requested and actual model identities recorded separately; `last_response_meta` from actual execution.
13. **Per-request attempts:** Attempt ledger is per-request, never cumulative.
14. **No secrets:** `ami_state.json` and all metadata contain no credential values/fragments/hashes.
15. **Credential references only:** `ProviderProfile.credential_env_name` stores env-var names, never values.
16. **Locality tri-state:** LOCAL/REMOTE/UNKNOWN; UNKNOWN not treated as local; provider/model locality precedence defined; conflicts fail closed for local-only.
17. **Provider health vs model verification:** Health check does not prove every model usable; model status tracked independently.
18. **Discovered vs usable:** Catalogue entries separate from configured/verified/unavailable/retired/currently usable.
19. **Unavailable models accurate:** Groq `llama-3.1-8b-instant`, NVIDIA gpt-oss (retired), omniroute-glm (refused) marked unavailable.
20. **Measured benchmarks:** Ollama tok/s values in `ami_state.json` labeled as measured, not guaranteed.
21. **Cost authorization fail-closed:** Unknown pricing refused without explicit auth; unknown price + auth + finite max → reject; unknown price + auth + no max → allow with warning; known price exceeding max → reject regardless of auth; max cost per request enforced; revalidated before every paid attempt including retries/fallback.
22. **Performance scoring measurement-availability-first:** Unbenchmarked models cannot win merely because they lack measurements; measured models always score better at slots 3–4 regardless of measurement value; performance subordinate to priority and hard constraints.
23. **Maximum-cost enforcement accuracy:** Estimated cost vs actual cost vs conservatively bounded cost vs provider-enforced spending limit distinguished; finite maximum requires conservative bounding before paid generation; provider spending-limit limitations documented; fail closed when maximum cannot be verified; actual cost exceeding estimate logged and reported.
24. **Authorization request-scoped identity:** `AuthorizationGrant` replaces `cost_authorized: bool`; grant contains `trace_id` matching the current request; `expires_at` with monotonic clock; revalidated before every paid attempt; never persisted; never transfers to another request; expired/malformed/future-dated grants rejected.
25. **Authorization scope:** `per_request` only; `per_session` not implemented in initial AMI (documented as future work).
26. **Maximum-cost authority invariant:** `PreparedRoutingDecision.max_cost` is single authoritative maximum; `AuthorizationGrant.max_cost` must not exceed it; grant must never increase configured maximum; missing/inconsistent maximum fails closed when finite maximum required.
27. **Deep immutability:** `ProviderCapability.provenance`, `ModelCapability.provenance`, `ModelProfile.suitability` use immutable tuples; `RoutingCandidate` and `PreparedRoutingDecision` contain only frozen snapshots; no mutable nested dicts.
28. **Authorization lifecycle:** Authorization does not survive the request or restart; mismatched/expired/missing/malformed grants rejected; new request requires fresh authorization.
29. **UI:** Model panel shows active model, scope, mode, locality, capabilities, health, performance; no keys shown.
30. **Intent handling:** Model commands deterministic; ordinary conversation mentioning model names does not trigger action; no VibeCoder/browser/filesystem/provider-setup invocation.
31. **Tests:** 25 regression tests pass; mocks for external providers; no paid inference; Ollama read-only GET only.
32. **Live verification:** Windows startup, registry, Ollama detection, identity, switching, routing, restrictions, fallback metadata, perf records, UI, no secret exposure — verified on actual machine.
33. **Reports:** `ALAN_MODEL_INTELLIGENCE_ARCHITECTURE_REPORT.md`, `ALAN_MODEL_INTELLIGENCE_IMPLEMENTATION_REPORT.md`, `ALAN_MODEL_INTELLIGENCE_TEST_REPORT.md` written; incomplete live verification reported honestly.
34. **No repo mutations:** No git reset/checkout/clean/revert/commit/push; no `.env` changes; no credential rotation.
35. **Migration separate:** Inline custom-provider key and `_SECRET_ENV_NAMES` gaps documented as separate workstream; not implemented in AMI.

---

## Implementation and migration phases diagram

```mermaid
gantt
    title AMI Implementation Phases (Revision 6)
    dateFormat  YYYY-MM-DD
    section Phase 1 - Registries + state + cost auth
    ProviderRegistry : 1d
    ModelRegistry : 1d
    CapabilityManager : 1d
    SelectionManager : 1d
    CostAuthorization : 0.5d
    ami_state.json schema : 0.5d
    section Phase 2 - Routing + identity + events
    PreparedRoutingDecision (model-level) : 1d
    RoutingIntelligence wiring : 1d
    Requested vs actual identity : 0.5d
    Router owns MODEL_COMPLETED : 0.5d
    section Phase 3 - UI
    Model panel controls : 1d
    Selection scope + mode + locality display : 0.5d
    No-key display : 0.5d
    section Phase 4 - Intents
    ModelIntentResolver + disambiguation : 1d
    Conflict resolution : 0.5d
    section Phase 5 - Tests
    25 regression tests : 2d
    Security + streaming tests : 1d
    section Phase 6 - Live verification
    Windows live verification : 1d
    Reports written : 1d
```

---

## Change summary — Revision 5 → Revision 6

| Area | Revision 5 | Revision 6 |
|---|---|---|
| Maximum-cost enforcement | Estimated cost vs actual cost distinction; brief note on provider spending limits | Explicit four-concept model (estimated, conservatively bounded, actual reported, provider-enforced); exhaustive decision table for token count/pricing combinations; finite maximum requires conservative bounding before paid generation; fail closed when maximum cannot be verified |
| Authorization expiry | Not specified | `AuthorizationGrant.expires_at` added; monotonic clock authoritative; checked before every paid attempt; expired/malformed/future-dated grants rejected |
| Authorization scope | `per_request` and `per_session` both listed as options | `per_request` only; `per_session` removed as implementation option, documented as future work |
| Maximum-cost authority | `PreparedRoutingDecision.max_cost` and `AuthorizationGrant.max_cost` both present without explicit invariant | Single authoritative maximum (`PreparedRoutingDecision.max_cost`); grant `max_cost` must not exceed decision max_cost; grant must never increase configured maximum; inconsistent/missing fails closed when finite max required |
| Cost authorization decision table | Did not include expiry check | Includes `Grant not expired?` column; expired grant → refuse |

---

## Genuinely unresolved decisions

1. **Performance window size:** Fixed N (last 50) vs time-based decay. Recommended: fixed N for simplicity.
2. **Streaming TTFT on fallback:** Measure vs skip. Recommended: measure only on successful first-chunk stream.
3. **`max_cost_per_request` default:** Null (unlimited) vs operator-defined default. Recommended: null initially; operator sets after cost policy review.
4. **Cost auth scope:** Per-request vs per-session. Per-request confirmed for initial AMI; per-session documented as future work only, not implemented.

---

**End of specification (Revision 6).** This document is a draft pending review. No implementation begins until approved.

File: `C:\work\Alan\ALAN_MODEL_INTELLIGENCE_DESIGN_SPEC_V6.md`