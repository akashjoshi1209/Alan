# ALAN Model Intelligence (AMI) Design Specification

**Project:** C:\work\Alan  
**Status:** Draft — pending user approval  
**Branch:** python-core (uncommitted changes preserved)  
**Related reports:** ALAN_PROVIDER_MODEL_INVENTORY.md, ALAN_PROVIDER_MODEL_INVENTORY.json, ALAN_RESPONSE_PROVENANCE_SECURITY_REMEDIATION_REPORT.md  
**Separate workstream:** Provider credential architecture and migration reports (pending)

---

## 1. Executive summary

### Purpose

Alan Model Intelligence (AMI) is a centralized model intelligence layer for ALAN. It gives ALAN a structured, persistent model registry; explicit model capability management; deterministic model selection and switching; authoritative per-response model identity; performance intelligence with moving averages; an upgraded model management UI; and deterministic natural-language model-management intents.

AMI extends ALAN's existing provider/model/router architecture. It does not create a parallel provider registry, parallel model list, or shadow router. All AMI registries are projections/adapters over the existing configuration and runtime objects (`config.py`, `settings.toml`, `custom_providers.json`, `llm/__init__.py`, `models/router.py`, `runtime.py`, `assistant.py`).

### Scope

In scope:

- ProviderRegistry and ModelRegistry as in-memory projections over existing config.
- Model capability system with SUPPORTED / UNSUPPORTED / UNKNOWN states, operator overrides, and capability provenance.
- Model discovery: separate discovered catalogue entries from configured, verified, unavailable, and currently usable models.
- Routing intelligence: hard constraints (privacy, local-only, cloud-only, capability requirements), scoring, hardware awareness, cost awareness, user preferences.
- Model selection and switching: exact model ID, provider ID, aliases; temporary/session/persistent scope with corrected precedence (explicit request > temporary > session > persistent > automatic).
- Request execution lifecycle for `Alan.ask()` and `Alan.stream()` with ranked routing used for both.
- Requested vs actual model identity, per-request attempt ledger, one authoritative completion event.
- Streaming metadata upgrade (same ranked routing as non-stream; TTFT and throughput measurement).
- Performance tracker with moving averages, feedback, and measured-but-not-guaranteed benchmarks.
- Model management UI in `index.html`: active model, scope, capabilities, health, performance, details, controls.
- Deterministic natural-language model-management intent recognition.
- Security boundaries: credential references only, no secret values in state or metadata, redaction.
- Failure modes and recovery; migration/rollout phases; acceptance criteria.
- 25 regression tests with mocks for external providers; safe read-only Ollama catalogue checks.

Out of scope (separate workstream, not bundled into AMI):

- Migration of the inline custom-provider API key in `custom_providers.json:17-22` out of the file.
- Addition of derived custom-provider env names to `_SECRET_ENV_NAMES` in `interfaces/types.py`.
- Provider credential architecture report and migration report (pending deliverables).
- Credential rotation, deletion, or regeneration.

### Design principles

1. **No parallel architecture.** Registries wrap existing configuration and runtime objects; they are not independent sources of truth.
2. **Existing objects remain authoritative.** `config.py`, `settings.toml`, `custom_providers.json`, `runtime.build_router()`, `ModelRouter` remain the sources of truth for providers, models, priorities, and routing.
3. **Requested vs actual identity separate.** The model the user asked for is recorded separately from the model that actually executed.
4. **Unknown = UNKNOWN.** Capabilities are never inferred from model names. SUPPORTED/UNSUPPORTED/UNKNOWN only, with provenance.
5. **User constraints override automatic scoring.** Local-only, cloud-only, cost, and manual selection are hard constraints.
6. **Precedence corrected.** Explicit per-request instruction > temporary > session > persistent > automatic. Persistent never overrides temporary.
7. **Credentials never stored.** AMI state stores only env-var names, never values, fragments, or hashes.
8. **Measured ≠ guaranteed.** Benchmark figures (Ollama tok/s, TTFT) are initial observations, updated over time, not permanent guarantees.
9. **One authoritative completion event.** `MODEL_COMPLETED` is emitted once per request (router is authoritative).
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
2. **Streaming bypasses ranking:** `Alan.stream()` uses `router.providers[0]` (registration order), not ranked routing.
3. **Requested identity lost:** `orchestrator.py:399` routes for `MODEL_ROUTED` but `complete()` at `:503` re-resolves independently; requested model not recorded in artifacts or failure events.
4. **Cumulative attempts:** `router.attempts` is a router-instance field, never cleared; not per-request.
5. **Double `MODEL_COMPLETED`:** Emitted by both router (`router.py:357-366`) and orchestrator (`orchestrator.py:526-535`).
6. **No switching intent:** No user-facing "select model", no temporary/session/persistent scope, no local-only/cloud-only toggles.
7. **No performance metrics:** `max_latency_ms` and `prompt_tokens` on `RoutingRequest` are unused; no TTFT/tok/s/token fields.
8. **Credential redaction gaps:** Derived custom-provider env names missing from `_SECRET_ENV_NAMES`; inline `api_key` in `custom_providers.json`.
9. **Unavailable models advertised:** Groq `llama-3.1-8b-instant` mismatch; NVIDIA gpt-oss retired 2026-11-18; omniroute-glm endpoint refused connection.
10. **Model panel is read-only text:** `index.html` model view dumps raw text; no selection, refresh, details, compare, history controls.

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
        AMI3[CapabilityManager - SUPPORTED/UNSUPPORTED/UNKNOWN + overrides]
        AMI4[SelectionManager - temp/session/persistent scope + precedence]
        AMI5[RoutingIntelligence - constraints + scoring + ranked selection]
        AMI6[PerformanceTracker - moving averages + TTFT/tok/s + feedback]
        AMI7[ModelIntentResolver - deterministic model-management intents]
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
    AMI4 --> AMI1
    AMI4 --> AMI2
    AMI4 --> AMI6
    AMI6 --> ST1
    AMI1 -.-> CFG1
    AMI2 -.-> CFG1
    AMI2 -.-> CFG2
    AMI1 -.-> CFG3
    CFG4 -.-> AMI1
    C5 --> AMI1
    ST1 -.-> AMI3
    ST1 -.-> AMI4
    ST1 -.-> AMI6
```

### 3.3 Data flow (read path)

1. User sends chat via `/api/chat` or says "use model X".
2. `NeonHandler` parses message; `tools_disallowed()` determines `allowed_tools`.
3. `AMI7` (ModelIntentResolver) checks for model-management intent first (switch, default, auto, local-only, cloud-only). If matched, handle deterministically without planner/VibeCoder/browser/filesystem/provider-setup.
4. Otherwise `Alan.ask()` → `Orchestrator.run()` → planner classifies category/complexity.
5. `AMI5` builds `RoutingRequest` with `prefer` from active selection (if any), `local_only`/`allow_remote` from constraints.
6. `AMI5` consults `AMI1` (providers) and `AMI2` (models) for eligibility; `AMI3` filters by capability requirements.
7. `AMI5` scores and ranks; winner selected once per request.
8. `C4.complete()` executes with retries/fallback; returns `(reply, actual_provider, meta)`.
9. `C1` populates `last_response_meta` with actual identity; `AMI6` records perf record.
10. UI renders response with metadata from `last_response_meta`.

---

## 4. Component responsibilities (proposed)

### 4.1 ProviderRegistry

- **File:** `src\alan\models\provider_registry.py` (proposed)
- **What it is:** In-memory projection over `config.PROVIDER_NAMES`, `config.API_KEY_ENV`, `config._PROVIDER_DEFAULTS`, `config.load_custom_providers()`, and `runtime.build_router()` candidates.
- **Responsibilities:**
  - Enumerate providers (built-in + custom) from existing config.
  - Expose `ProviderProfile` per provider: stable_id, display_name, provider_type, credential_env_name (reference only), endpoint_ref, local flag, priority, categories, capabilities, status, last_check.
  - Never read or store credential values; only env-var names.
  - Reflect `available()` from the underlying provider instance (key presence for cloud, `/api/tags` probe for Ollama).
  - Rebuilt on `reload_router()` or settings change; never an independent source of truth.
- **Relationships:** Owned by AMI5 (RoutingIntelligence); consulted by AMI4 (SelectionManager).

### 4.2 ModelRegistry

- **File:** `src\alan\models\model_registry.py` (proposed)
- **What it is:** In-memory projection over configured models (settings.toml + custom_providers.json) plus discovered catalogue entries (Ollama `/api_tags`, OpenRouter/Groq catalogues when reachable).
- **Responsibilities:**
  - Expose `ModelProfile` per model: stable_id, display_name, provider_id, model_id, family, local flag, context/output limits, capabilities, suitability, measured perf, status.
  - Separate discovered catalogue entries from configured, verified, unavailable, and currently usable models.
  - Never infer capabilities from model names; default UNKNOWN.
  - Apply operator overrides from `ami_state.json`.
- **Relationships:** Owned by AMI5; consulted by AMI3 (capability filtering) and AMI4 (selection).

### 4.3 CapabilityManager

- **File:** `src\alan\models\capability_manager.py` (proposed)
- **What it is:** Manages the three-layer capability separation.
- **Responsibilities:**
  - `ProviderCapability`: what the provider/endpoint can reach (network, auth, local process).
  - `ModelCapability`: tool_calling, vision, audio, reasoning, streaming, structured_output; each SUPPORTED/UNSUPPORTED/UNKNOWN with provenance.
  - `RuntimeCapability`: execution, browser, coding (existing ALAN concepts, unchanged).
  - Apply operator overrides from `ami_state.json`.
  - A model is usable only when provider + required model capabilities are both available.
  - UNKNOWN capability must not be treated as SUPPORTED; unknown optional capabilities do not block ordinary text generation.
- **Relationships:** Consulted by AMI5 during eligibility filtering.

### 4.4 SelectionManager

- **File:** `src\alan\models\selection_manager.py` (proposed)
- **What it is:** Manages model selection scope and precedence.
- **Responsibilities:**
  - Track three scopes: temporary (one request), session (until desktop session ends), persistent (survives restart, stored in `ami_state.json`).
  - Precedence: explicit per-request instruction > temporary > session > persistent > automatic ranked routing.
  - Resolve provider-only selection (ranked within provider) and exact model selection (provider ID + model ID).
  - Alias/display-name resolution must be unambiguous; fail honestly on ambiguity.
  - Expose `is_automatic()`, `active_selection()`, `clear_selection()`.
  - UI displays selected model, scope, and whether automatic routing is active.
- **Relationships:** Provides `prefer` value to AMI5; consulted by AMI7 for natural-language commands.

### 4.5 RoutingIntelligence

- **File:** `src\alan\models\routing_intelligence.py` (proposed)
- **What it is:** Extends `ModelRouter` eligibility/scoring with AMI constraints and scoring.
- **Responsibilities:**
  - Build `RoutingRequest` from planner category/complexity + SelectionManager `prefer` + constraints.
  - Hard constraints: privacy (local-only filter), capability requirements, cost/auth policies, local-only/cloud-only.
  - Scoring: complexity match, capability match, measured latency/tok/s/TTFT, hardware load, availability, cost, user preference, locality tie-break.
  - No LLM used for routing decisions.
  - Resolve eligibility and winner once per request; return requested + actual identity.
  - Circuit breaker integration (existing `CLOSED`/`OPEN`/`HALF_OPEN`).
- **Relationships:** Wraps `ModelRouter.eligible()`/`route()`/`complete()`; does not replace them.

### 4.6 PerformanceTracker

- **File:** `src\alan\models\performance_tracker.py` (proposed)
- **What it is:** Records and aggregates performance measurements.
- **Responsibilities:**
  - Record `PerfRecord` per request: provider, model, task_category, load_time, ttft, duration, prompt_tokens, completion_tokens, toks_per_s, retries, fallbacks, provider_error, feedback.
  - Moving averages per (provider, model, task_category).
  - No secrets in metrics.
  - Initial Ollama benchmarks (qwen3.5: 30-38 tok/s for 0.8b, 20-25 for 2b, 9.6 for 4b, 6.4 for 9b) seeded as measured observations, not guarantees.
  - Persisted to `ami_state.json`; rebuilt if corrupted.
- **Relationships:** Consulted by AMI5 scoring; UI displays estimated/measured speed.

### 4.7 ModelIntentResolver

- **File:** `src\alan\core\model_intent_resolver.py` (proposed)
- **What it is:** Deterministic recognition of model-management intents in user text.
- **Responsibilities:**
  - Recognize: "use X", "switch to X", "make X my default", "use automatic selection", "local only", "cloud only", "show models", "model details", "refresh models", "compare models", "model history".
  - Must NOT invoke VibeCoder, browser search, filesystem tools, or provider setup.
  - Validated registry lookups, not only model-generated JSON.
  - Return structured intent (action, target model/provider, scope) or None.
- **Relationships:** Consulted by `NeonHandler` before planner; handled by SelectionManager.

### 4.8 Model management UI (proposed changes to `index.html`)

- Active model/provider display with local/cloud badge.
- Selection scope indicator (temporary/session/persistent/automatic).
- Available models list, grouped by provider.
- Capabilities per model (tool/vision/audio/reasoning/streaming/structured output) with UNKNOWN shown as "unknown".
- Availability/health status (configured/verified/unavailable).
- Estimated/measured speed (tok/s, TTFT) marked as measured, not guaranteed.
- Controls: select model, set default, clear selection (auto), local-only toggle, cloud-only toggle, refresh, details, compare, history.
- Never show keys or key fragments.
- Preserve existing visual design; additive controls only.

---

## 5. Data models (proposed)

### 5.1 ProviderProfile

```python
@dataclass(frozen=True)
class ProviderCapability:
    network_reachable: bool  # SUPPORTED/UNSUPPORTED/UNKNOWN as str enum
    auth_configured: bool
    local_process: bool

@dataclass(frozen=True)
class ProviderProfile:
    stable_id: str                 # e.g. "groq", "nvidia-nemotron", "ollama"
    display_name: str              # e.g. "Groq", "NVIDIA Nemotron", "Ollama (local)"
    provider_type: str             # "openai_compatible", "anthropic", "ollama"
    credential_env_name: str | None  # env-var reference only, never the value
    endpoint_ref: str | None       # base_url or None
    local: bool
    priority: int
    categories: list[ModelCategory]
    capabilities: ProviderCapability
    status: ProviderStatus         # configured / available / unavailable / key_missing
    last_check: datetime | None
```

### 5.2 ModelCapability

```python
class CapabilityState(str, Enum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"

class CapabilityProvenance(str, Enum):
    OPERATOR_OVERRIDE = "operator_override"
    PROVIDER_REPORTED = "provider_reported"
    RUNTIME_VERIFIED = "runtime_verified"
    UNKNOWN_UNVERIFIED = "unknown_unverified"

@dataclass(frozen=True)
class ModelCapability:
    tool_calling: CapabilityState = CapabilityState.UNKNOWN
    vision: CapabilityState = CapabilityState.UNKNOWN
    audio: CapabilityState = CapabilityState.UNKNOWN
    reasoning: CapabilityState = CapabilityState.UNKNOWN
    streaming: CapabilityState = CapabilityState.UNKNOWN
    structured_output: CapabilityState = CapabilityState.UNKNOWN
    provenance: dict[str, CapabilityProvenance] = field(default_factory=dict)
    # key = capability name, value = how it was determined
```

### 5.3 ModelProfile

```python
@dataclass
class ModelProfile:
    stable_id: str                 # registry stable ID, e.g. "groq-llama-3.1-8b-instant"
    display_name: str
    provider_id: str               # references ProviderProfile.stable_id
    model_id: str                  # exact model ID sent to provider API
    family: str | None
    local: bool
    context_limit: int | None
    output_limit: int | None
    capabilities: ModelCapability
    suitability: dict[str, str]    # coding/planning/conversation -> "suitable"/"unsuitable"/"unknown"
    measured_toks_per_s: float | None
    measured_ttft_s: float | None
    measured_latency_s: float | None
    cost_per_1k_tokens: float | None
    last_success: datetime | None
    status: ModelStatus            # discovered / configured / verified / unavailable / retired
    discovery_source: str | None   # "catalogue", "settings", "custom_providers", "ollama_tags"
```

### 5.4 RoutingDecision

```python
@dataclass(frozen=True)
class RoutingDecision:
    requested_model: ModelRef | None     # what user asked for (provider+model or provider-only)
    actual_provider: str                 # provider.name that executed
    actual_model: str                    # provider.model that executed
    local: bool
    fallback: bool
    retry_count: int
    trace_id: str
    explanation: str                     # short, human-observable, no CoT
    attempt_ledger: list[AttemptRecord]  # per-request, not cumulative
```

### 5.5 AttemptRecord

```python
@dataclass(frozen=True)
class AttemptRecord:
    provider: str
    model: str
    outcome: str                         # "success", "transient_error", "fatal_error"
    error: str | None                    # redacted
    duration_ms: float
    retry_number: int                    # within this request only
```

### 5.6 PerfRecord

```python
@dataclass
class PerfRecord:
    provider: str
    model: str
    task_category: str
    load_time_s: float
    ttft_s: float | None
    duration_s: float
    prompt_tokens: int | None
    completion_tokens: int | None
    toks_per_s: float | None
    retries: int
    fallbacks: int
    provider_error: str | None           # redacted
    feedback: str | None                 # user thumbs up/down or None
    timestamp: datetime
```

### 5.7 SelectionState

```python
@dataclass
class SelectionState:
    scope: SelectionScope                # temporary / session / persistent / automatic
    provider_id: str | None
    model_id: str | None                 # None means provider-only selection
    set_at: datetime
    expires_at: datetime | None          # None for persistent/session
```

### 5.8 SelectionScope

```python
class SelectionScope(str, Enum):
    TEMPORARY = "temporary"    # one request
    SESSION = "session"        # until desktop session ends
    PERSISTENT = "persistent"  # survives restart, in ami_state.json
    AUTOMATIC = "automatic"    # no manual override
```

### 5.9 AMI state file (`config/ami_state.json`, proposed, gitignored)

```json
{
  "version": 1,
  "capability_overrides": {
    "groq-llama-3.1-8b-instant": {
      "tool_calling": "supported",
      "vision": "unsupported",
      "provenance": "operator_override"
    }
  },
  "performance": {
    "ollama-qwen3.5-4b": {
      "toks_per_s": 9.6,
      "ttft_s": 0.4,
      "samples": 3,
      "last_measured": "2026-11-20T..."
    }
  },
  "health": {
    "ollama": {"last_check": "...", "status": "available"},
    "nvidia-gpt-oss": {"last_check": "...", "status": "unavailable", "reason": "retired 2026-11-18"}
  },
  "selection": {
    "persistent": {"provider_id": "ollama", "model_id": "qwen3.5:4b"},
    "session": null,
    "temporary": null
  }
}
```

### 5.10 Persistence rules

- `ami_state.json` is supplementary only; never duplicates provider definitions, endpoints, priorities, or credential values.
- File is gitignored; versioned (`version` field); validated on load; safe to rebuild if corrupted (regenerate from existing config + empty performance/health/selection).
- Credential values never enter AMI state or metadata. Only `credential_env_name` references.
- Performance and health data are measured observations, not guarantees.

### 5.11 Schema example (sanitized)

```json
{
  "version": 1,
  "capability_overrides": {},
  "performance": {
    "ollama-qwen3.5-0.8b": {"toks_per_s": 34.0, "ttft_s": 0.2, "samples": 5, "last_measured": null}
  },
  "health": {
    "groq": {"last_check": null, "status": "available"},
    "nvidia-gpt-oss": {"last_check": null, "status": "unavailable", "reason": "retired"}
  },
  "selection": {
    "persistent": null,
    "session": null,
    "temporary": null
  }
}
```

---

## 6. Model capability system

### 6.1 Three-layer separation

| Layer | What it describes | Examples | Existing location |
|---|---|---|---|
| Provider capability | What the provider/endpoint can reach | network reachable, auth configured, local process | `Provider.available()`, `local` flag |
| Model capability | What the model can do | tool_calling, vision, audio, reasoning, streaming, structured_output | Currently inferred from name in `as_model_provider()` — to be replaced |
| Runtime capability | What ALAN can execute locally | execution, browser, coding | `interfaces/capabilities.py` (unchanged) |

### 6.2 Capability states

- **SUPPORTED:** Evidence exists (operator override, provider-reported, or runtime-verified) that the capability works.
- **UNSUPPORTED:** Evidence exists that the capability does not work.
- **UNKNOWN:** No evidence either way. Default for all capabilities.

### 6.3 Provenance

Every non-UNKNOWN capability carries provenance:
- `operator_override`: Declared in `ami_state.json` capability_overrides.
- `provider_reported`: Reported by the provider implementation.
- `runtime_verified`: Verified by a successful runtime call exercising the capability.
- `unknown_unverified`: Default; no evidence.

### 6.4 Rules

1. Capabilities are never inferred from model names. `as_model_provider()` `_infer_categories()` fallback is replaced by registry lookup; unknown stays UNKNOWN.
2. An UNKNOWN capability must not be treated as SUPPORTED. A model with unknown vision is not selected for vision tasks.
3. Unknown optional capabilities do not block ordinary text generation when the model is otherwise usable.
4. A model is usable only when provider capability (available/auth) AND required model capability are both satisfied.
5. Existing verified capabilities may be retained only when supported by actual configuration or test evidence, not by prior name inference.
6. Capability evaluation happens at eligibility time in AMI5 (RoutingIntelligence).

### 6.5 Capability evaluation diagram

```mermaid
flowchart TD
    A[Task requires capability] --> B{Capability state for model?}
    B -->|SUPPORTED| C[Provider available?]
    B -->|UNKNOWN| D[Block for required capability<br/>Allow for optional text gen]
    B -->|UNSUPPORTED| E[Exclude model]
    C -->|Yes| F[Model eligible]
    C -->|No| E
    D -->|Required| E
    D -->|Optional| F
```

### 6.6 Trade-offs

- Conservative (all UNKNOWN by default): Safe but may block tool/vision use until proven. Mitigated by operator override file and optional-capability rule.
- Aggressive (infer from name): Faster UX but violates the UNKNOWN rule and risks selecting a model for a task it cannot perform. Rejected.

---

## 7. Model discovery and availability

### 7.1 Four model categories

| Category | Definition | Source | Example |
|---|---|---|---|
| Discovered | Catalogue entries observed from provider endpoints or Ollama `/api/tags`; not necessarily configured | Ollama `/api/tags`, provider catalogues when reachable | `qwen3.5:9b` from Ollama tags |
| Configured | Listed in `settings.toml` or `custom_providers.json`; may or may not be available | `config.py`, `settings.toml`, `custom_providers.json` | `groq/llama-3.1-8b-instant` |
| Verified | Configured and confirmed available at runtime (provider `available()` returned true) | `provider.available()` probe | `ollama/qwen3.5:4b` |
| Unavailable | Configured but provider reports unavailable, key missing, endpoint refused, or retired | `available()` false, endpoint errors, retirement date | `nvidia-gpt-oss` (retired 2026-11-18), `omniroute-glm` (connection refused) |
| Currently usable | Verified + passes capability + constraint filters for the current request | Runtime eligibility at request time | Varies per request |

### 7.2 Catalogue vs usable (rule)

Discovered catalogue entries are never advertised as usable until they pass: configured OR explicitly added, provider available, required capabilities satisfied, and hard constraints met. The UI must show separate counts: discovered, configured, verified, unavailable, currently usable.

### 7.3 Handling specific known cases

- `groq` / `llama-3.1-8b-instant`: Configured in settings.toml but reported unavailable; mark unavailable, do not advertise as usable.
- `nvidia-gpt-oss` / `openai/gpt-oss-20b`: Retired 2026-11-18T08:00:00Z; mark retired/unavailable with reason.
- `omniroute-glm` / `cfp/zai-org/glm-5.2`: Endpoint refused connection (WinError 10061); mark unavailable.
- Ollama models (`qwen3.5:0.8b`, `2b-q4_K_M`, `4b`, `9b`, `qwen2.5-coder:7b`): Verified via `/api/tags`; measured tok/s recorded as initial benchmarks.

### 7.4 Discovery flow

```
Ollama /api_tags → discovered local models
Provider catalogues (read-only GET) → discovered cloud models
settings.toml + custom_providers.json → configured models
provider.available() → verified / unavailable
capability + constraint filter → currently usable (per request)
```

---

## 8. Routing algorithm

### 8.1 Eligibility (hard constraints, applied in order)

1. **Provider availability:** `provider.available()` must be true.
2. **Circuit breaker:** `OPEN` providers skipped; `HALF_OPEN` allowed one trial.
3. **Privacy filter:** If `local_only` or `allow_remote=False`, remote providers excluded (never ranked lower — never considered).
4. **Capability filter:** Required model capabilities must be SUPPORTED (not UNKNOWN/UNSUPPORTED).
5. **Cost/auth policy:** No paid calls without authorization; respect local-only/cloud-only preferences.
6. **Manual preference:** If `prefer` is set (provider name or exact model ID), filter to matching candidates.

### 8.2 Scoring (tuple compared left to right)

| Slot | Signal | Direction | Notes |
|---|---|---|---|
| 0 | `prefer` match | exact match = -100 | From SelectionManager active selection |
| 1 | Capability match | required capability SUPPORTED = 0, else +10 | Specialist bonus |
| 2 | Operator `priority` | lower wins | From settings.toml / custom_providers.json |
| 3 | Measured performance | toks_per_s, latency, TTFT | Moving average; higher toks = better |
| 4 | Locality | local = -1 | Tie-break only |

### 8.3 Task classification

Planner produces `ModelCategory` (fast, reasoning, coding, vision, embedding, general) and complexity (small integer). These feed the `RoutingRequest`. No LLM used for routing decisions.

### 8.4 Hardware awareness

- Local models: measured Ollama tok/s as initial benchmark; CPU-only GT 730, Vega 7 iGPU, no usable CUDA.
- Cloud models: no hardware dependency; network latency considered.
- Hardware load not directly measured; inferred from recent duration/toks_per_s.

### 8.5 Cost awareness

- `cost_per_1k_tokens` field on ModelProfile (optional, operator-provided).
- User cost constraints (local-only, cloud-only, max cost) are hard constraints that override scoring.
- No paid inference without authorization.

### 8.6 User preferences override scoring

Manual selection (provider or exact model) takes precedence over automatic scoring. Local-only/cloud-only are hard filters. Cost limits are hard filters.

### 8.7 Routing decision output

`RoutingDecision` with requested_model, actual_provider, actual_model, local, fallback, retry_count, trace_id, explanation, attempt_ledger. Explanation is short and human-observable (no private chain-of-thought).

### 8.8 Diagram

```mermaid
flowchart TD
    A[RoutingRequest] --> B[Provider available?]
    B -->|No| C[Exclude]
    B -->|Yes| D[Circuit breaker OPEN?]
    D -->|Yes| C
    D -->|No| E[Privacy filter: local_only?]
    E -->|Yes & remote| C
    E -->|No| F[Required capability SUPPORTED?]
    F -->|No| C
    F -->|Yes| G[Cost/auth policy OK?]
    G -->|No| C
    G -->|Yes| H[prefer filter match?]
    H -->|No| C
    H -->|Yes| I[Score tuple]
    I --> J[Sort ascending]
    J --> K[Winner = actual provider/model]
    K --> L[RoutingDecision emitted]
```

### 8.9 Trade-offs

- Reusing existing `ModelRouter.eligible()` scoring tuple: minimal change, consistent with existing tests. Extended with capability filter and performance slot.
- Performance slot added after priority: preserves operator intent as primary, uses measured data as tie-breaker/refinement.
- No LLM for routing: deterministic, auditable, no cost/auth exposure for routing decisions.

---

## 9. Model selection and switching

### 9.1 Selection scopes

| Scope | Lifetime | Storage | Precedence |
|---|---|---|---|
| Temporary | One request | In-memory, cleared after request | 2 (after explicit per-request) |
| Session | Until desktop session ends/restart | In-memory | 3 |
| Persistent | Survives restart | `ami_state.json` | 4 |
| Automatic | No override | None | 5 |

### 9.2 Precedence (corrected)

1. Explicit model instruction for the current request.
2. Active temporary selection.
3. Active session selection.
4. Persistent user default.
5. Automatic ranked routing.

Persistent never overrides temporary. This corrects the originally proposed `persistent > session > temporary` ordering.

### 9.3 Selection identity

- **Provider-only:** `groq`, `nvidia-nemotron`, etc. → ranked routing within that provider.
- **Exact model:** provider ID + exact model ID → that specific model if available.
- Exact model selection takes precedence when uniquely identified and available.
- Display names and aliases resolve unambiguously; ambiguity → honest error, no silent substitution.
- If requested exact model unavailable: explain, do not silently substitute.
- Never claim a requested model was used unless execution metadata confirms it.

### 9.4 Natural-language commands

| Phrase | Scope | Action |
|---|---|---|
| "Use Qwen 2B for this answer" | Temporary | Set temporary for this request only |
| "Switch to Nemotron" | Session | Set session-level selection |
| "Make Qwen 2B my default model" | Persistent | Write to `ami_state.json`, survives restart |
| "Use automatic model selection" | Clear | Clear all manual overrides, return to automatic |

### 9.5 SelectionManager API (proposed)

```python
class SelectionManager:
    def active_selection(self) -> SelectionState | None
    def set_temporary(self, provider_id: str, model_id: str | None) -> None
    def set_session(self, provider_id: str, model_id: str | None) -> None
    def set_persistent(self, provider_id: str, model_id: str | None) -> None
    def clear_selection(self) -> None
    def resolve_prefer(self) -> str | None  # provider name or model ID for RoutingRequest.prefer
    def is_automatic(self) -> bool
```

### 9.6 Diagram

```mermaid
flowchart TD
    A[User request] --> B[Explicit model instruction?]
    B -->|Yes| C[Apply for this request only]
    B -->|No| D[Active temporary selection?]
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
```

### 9.7 Trade-offs

- Three scopes with corrected precedence: matches user intent ("for this answer" should not be overridden by persistent default).
- Exact model preferred over provider-only: unambiguous identity; requires registry stable ID mapping.
- Alias resolution must be unambiguous: prevents silent wrong-model selection.

---

## 10. Request execution lifecycle

### 10.1 Non-streaming (`Alan.ask()`)

```
1. NeonHandler receives /api/chat {text}
2. tools_disallowed(text) → allowed_tools (frozenset() if no-tools)
3. ModelIntentResolver checks for model-management intent:
   - If matched: handle deterministically (switch/set default/clear/local-only/cloud-only/show models)
   - Must NOT invoke VibeCoder, browser search, filesystem tools, or provider setup
   - Return structured reply without planner
4. If not a model-management intent: Alan.ask(text, allowed_tools)
5. Orchestrator.run():
   a. Planner classifies → category, complexity
   b. Build RoutingRequest(category, complexity, local_only, prefer from SelectionManager)
   c. RoutingIntelligence.resolve_once():
      - Eligibility filter (availability, breaker, privacy, capability, cost/auth, prefer)
      - Score and rank
      - Winner selected ONCE per request
      - Record requested model identity
   d. router.complete() with same routing object:
      - candidates = eligible(req)[:max_attempts]
      - Loop _try_provider() with retries/backoff
      - Return (reply, actual_provider, meta: retry_count, fallback, attempts, trace_id)
   e. Record actual identity separately from requested
   f. Emit ONE authoritative MODEL_COMPLETED event (router is authoritative)
   g. On failure: MODEL_COMPLETION_FAILED with last attempted provider/model
6. Alan.populates last_response_meta with actual identity
7. PerformanceTracker records PerfRecord
8. Return reply + metadata to NeonHandler
9. NeonHandler returns JSON {reply, provider, model, local, retry_count, fallback, trace_id}
```

### 10.2 Streaming (`Alan.stream()`)

```
1. Same eligibility and winner resolution as non-streaming (steps 1-3 above)
2. Winner selected ONCE per request (NOT providers[0])
3. Obtain stream iterator from winning provider
4. Retries only before first chunk; after first chunk, no failover
5. On pre-chunk failure: fallback to next eligible provider supported
6. On post-chunk failure: preserve partial output, report failure accurately, no silent restart
7. Stream metadata (provider, model, local, retry_count, fallback, trace_id, ttft, toks_per_s)
   exposed via last_response_meta
8. Exactly one MODEL_COMPLETED event per request
```

### 10.3 Failure handling

| Failure | Behavior |
|---|---|
| Provider unavailable | Exclude from eligibility; try next candidate |
| Transient error | Retry with backoff (up to max_attempts) |
| Fatal error | Move to next candidate; record attempt |
| All candidates exhausted | NoModelAvailable → honest error; no silent fallback |
| Stream failure after first chunk | Preserve partial output; report failure; document limitation |
| Requested model unavailable | Explain; do not substitute |
| Corrupt ami_state.json | Rebuild from existing config; empty performance/health/selection |

### 10.4 Execution lifecycle diagram

```mermaid
sequenceDiagram
    participant U as User
    participant N as NeonHandler
    participant M as ModelIntentResolver
    participant A as Alan.ask/stream
    participant O as Orchestrator
    participant R as RoutingIntelligence
    participant X as ModelRouter
    participant P as llm.Provider
    participant T as PerformanceTracker

    U->>N: /api/chat {text}
    N->>M: check model-management intent
    alt intent matched
        M-->>N: deterministic reply (no planner)
    else intent not matched
        N->>A: ask(text, allowed_tools)
        A->>O: run()
        O->>Planner: category, complexity
        O->>R: resolve_once(routing)
        R->>R: eligibility + score + rank
        R-->>O: winner (requested + actual identity recorded)
        O->>X: complete() with routing
        X->>P: try provider(s) with retries
        P-->>X: reply
        X-->>O: (reply, actual_provider, meta)
        O->>O: emit MODEL_COMPLETED (once)
        O->>T: record PerfRecord
        A-->>A: last_response_meta = actual identity
        A-->>N: reply + meta
        N-->>U: JSON {reply, provider, model, local, retry_count, fallback, trace_id}
    end
```

### 10.5 Trade-offs

- Resolve once per request: prevents route()/complete() divergence; ensures requested vs actual consistency.
- One authoritative MODEL_COMPLETED: router is authoritative; removes duplicate event confusion.
- Streaming uses ranked routing: consistent identity between ask and stream; small behavioral change from providers[0].
- Per-request attempt ledger: fixes cumulative-attempts bug; attempts cleared per request.

---

## 11. Requested versus actual model identity

### 11.1 Problem (from audit)

Today the model the user asked for (`orchestrator.py:399`) is not recorded separately from the model that executed (`router.complete()` at `:503`). Failure events use `router.attempts[-1]` (last attempted), not the requested model. `attempts` is cumulative across requests.

### 11.2 Solution

- `RequestedModelRef`: provider ID and/or model ID the user requested (from SelectionManager `prefer` or explicit instruction).
- `ActualModelRef`: provider.name and provider.model from the provider that actually executed.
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
| Provider selection | `providers[0]` (registration order) | Ranked winner (same as ask) |
| Metadata | None via last_response_meta | Full identity meta |
| Failover after first chunk | Not supported (documented) | Not supported (preserved); partial output kept |
| TTFT/throughput | Not measured | Measured when reliable |
| Attempt ledger | Cumulative | Per-request |

### 12.2 Failure behavior

- Before first chunk: fallback to next eligible provider when safe.
- After first chunk: no silent restart or model mixing; partial output preserved; failure reported accurately.
- Limitation documented in UI and spec.

### 12.3 TTFT measurement

Time-to-first-token measured from stream start to first chunk yielded. Only recorded when reliable (not on fallback mid-stream).

---

## 13. Performance intelligence

### 13.1 Metrics collected

| Metric | Definition | Source |
|---|---|---|
| load_time_s | Time to initialize provider/model | Router attempt record |
| ttft_s | Time to first token (streaming) | Stream iterator |
| duration_s | Total generation time | Router attempt record |
| prompt_tokens | Input token count | Provider (if available) |
| completion_tokens | Output token count | Provider (if available) |
| toks_per_s | completion_tokens / duration_s | Computed |
| retries | Retry count within request | Attempt ledger |
| fallbacks | Whether fallback occurred | Router meta |
| provider_error | Provider error message (redacted) | Attempt record |
| task_category | Planner category | Orchestrator |
| feedback | User thumbs up/down | UI (optional) |

### 13.2 Moving averages

- Per (provider, model, task_category): moving average of toks_per_s, ttft_s, duration_s.
- Window-based decay (e.g., last N measurements) to reflect recent performance.
- No secrets in metrics.

### 13.3 Initial benchmark data (measured observations, not guarantees)

| Model | toks_per_s | Notes |
|---|---|---|
| qwen3.5:0.8b | 30–38 | CPU-only, Ollama |
| qwen3.5:2b-q4_K_M | 20–25 | CPU-only |
| qwen3.5:4b | 9.6 | CPU-only |
| qwen3.5:9b | 6.4 | CPU-only |

These are seeded into `ami_state.json` performance section as initial measurements. Updated over time via measured requests. Never treated as permanent guarantees.

### 13.4 Use in routing

- Performance is slot 3 in the scoring tuple (after priority).
- Higher toks_per_s and lower latency improve rank, but never override hard constraints (privacy, capability, cost/auth).
- Speed does not imply accuracy; quality is not scored by performance metrics alone.

### 13.5 Diagram

```mermaid
flowchart TD
    A[Request completes] --> B[Record PerfRecord]
    B --> C[Aggregate moving average per provider/model/category]
    C --> D[Used as scoring slot 3 in routing]
    D --> E[Hard constraints still override]
    E --> F[UI displays measured speed as observation]
    F --> G[Label: "measured, not guaranteed"]
```

### 13.6 Trade-offs

- Moving averages smooth transient spikes but may lag sudden degradation. Acceptable for routing hints; not used for hard guarantees.
- Token counts depend on provider reporting; when unavailable, fields are None (not estimated).

---

## 14. Model management UI

### 14.1 Location

`src\alan\desktop\resources\neon\index.html` — additive controls only; preserve existing visual design.

### 14.2 Model view (active model)

- Active model/provider name with local/cloud badge.
- Selection scope: temporary / session / persistent / automatic.
- Whether automatic routing is active.
- Last check time and health status.

### 14.3 Model list

- Available models grouped by provider.
- Each row: model ID, family, local/cloud, context/output limits, capabilities (tool/vision/audio/reasoning/streaming/structured output with UNKNOWN shown as "unknown"), availability status, estimated/measured speed.
- Discovered catalogue entries shown separately from configured/verified/unavailable.

### 14.4 Controls

- Select model (opens provider grouping + model picker).
- Set as default (persistent) / set for session / use for this request (temporary).
- Clear selection (return to automatic).
- Local-only toggle / cloud-only toggle.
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
    A[Model view] --> B[Active model + scope]
    A --> C[Model list grouped by provider]
    C --> D[Capabilities + health + speed]
    B --> E[Controls: select/set default/clear/local-only/cloud-only/refresh/details/compare/history]
    D --> F[No keys or key fragments shown]
```

---

## 15. Natural-language intent handling

### 15.1 ModelIntentResolver (proposed)

File: `src\alan\core\model_intent_resolver.py`

Recognizes deterministic model-management phrases:
- `use <model>` → temporary selection
- `switch to <model>` → session selection
- `make <model> my default` → persistent selection
- `use automatic model selection` / `clear model selection` → clear overrides
- `local only` / `cloud only` → constraint toggle
- `show models` / `model list` → list available models
- `model details <model>` → capability/perf details
- `refresh models` → re-check availability
- `compare <model1> <model2>` → side-by-side
- `model history` → recent selections

### 15.2 Constraints

- Must NOT invoke VibeCoder, browser search, filesystem tools, or provider setup.
- Validated registry lookups, not only model-generated JSON.
- If a phrase matches both a model-management intent and an existing Alan intent, model-management intent takes precedence for model-specific phrases (e.g., "use Qwen" is clearly a model command).
- Unknown phrases fall through to normal planner routing.

### 15.3 Conflict resolution

| Situation | Resolution |
|---|---|
| "use Qwen" + planner would code-route | Model-management intent wins (explicit model instruction) |
| "switch to X" + no-tools restriction | Still allowed (model selection is not a tool) |
| Ambiguous model name | Honest error, list candidates, no silent substitution |
| Requested model unavailable | Explain, offer alternatives, no silent fallback |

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

- `local_only` is a hard filter: remote models never considered when set.
- `cloud_only` (user preference): local models excluded when set.
- Private requests (memory-touching) stay local regardless of priority (existing behavior preserved).

### 16.4 Data retention

- `ami_state.json`: performance, health, capability overrides, selection preferences. No credentials.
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
| Corrupt `ami_state.json` | JSON parse error / schema validation fail | Rebuild from existing config; empty performance/health/selection; log warning |
| Network failure | Provider `chat()`/`stream()` exception | Retry with backoff; failover; record provider_error |
| Timeout | `max_latency_ms` or socket timeout | Treat as transient; retry; failover if exhausted |
| Streaming failure after first chunk | Exception after first yield | Preserve partial output; report failure; no silent model mix |
| Fallback exhaustion | All candidates exhausted | `NoModelAvailable`; honest error; no silent fallback |
| Requested model unavailable | Selection target not in verified set | Explain; offer available alternatives; do not substitute |
| Credential missing | `available()` false due to key missing | Show `has_key=false`; guide user to settings; no key values in UI |

### 18.1 Recovery diagram

```mermaid
flowchart TD
    A[Failure occurs] --> B{Type?}
    B -->|Provider unavailable| C[Exclude; try next]
    B -->|Transient error| D[Retry with backoff]
    B -->|Fatal error| E[Next candidate]
    B -->|Stream post-chunk| F[Preserve partial; report]
    B -->|All exhausted| G[NoModelAvailable; honest error]
    B -->|Corrupt state| H[Rebuild from config]
    C -->|Success| I[Return reply + metadata]
    D -->|Success| I
    D -->|Exhausted| E
    E -->|Success| I
    E -->|Exhausted| G
    F --> J[Return partial + failure report]
    G --> K[User-facing error with alternatives]
    H --> L[Continue with empty AMI state]
```

---

## 19. Migration and rollout plan

### 19.1 Phases

| Phase | Work | Compatibility | Rollback |
|---|---|---|---|
| 1 | Create `provider_registry.py`, `model_registry.py`, `capability_manager.py`, `selection_manager.py`, `routing_intelligence.py`, `performance_tracker.py`, `model_intent_resolver.py`, `ami_state.json` schema | Additive; existing config/runtime untouched | Delete new files; `ami_state.json` is gitignored |
| 2 | Wire `RoutingIntelligence` into `Orchestrator.run()` and `Alan.stream()`; resolve once per request; requested vs actual identity | Behavioral change: streaming now uses ranked routing | Revert wiring to existing `router.complete()` / `providers[0]` |
| 3 | UI controls in `index.html`: model list, selection, scope, capabilities, health, performance, controls | Additive to existing UI | Revert `index.html` (git-tracked) |
| 4 | Natural-language `ModelIntentResolver`; deterministic model commands | Additive; falls through to planner for non-model phrases | Remove resolver call; planner unchanged |
| 5 | 25 regression tests; run targeted + full suite; fix regressions | Additive tests | N/A (tests only) |
| 6 | Live Windows verification: startup, registry, Ollama detection, identity, switching, routing, restrictions, fallback metadata, perf records, UI, no secret exposure | Read-only verification | N/A |

### 19.2 Backward compatibility

- Existing `config.py`, `settings.toml`, `custom_providers.json`, `runtime.build_router()`, `ModelRouter` remain authoritative and unchanged in behavior.
- `Router.eligible()`/`route()`/`complete()` signatures unchanged; AMI wraps them.
- `Alan.ask()` and `Alan.stream()` signatures unchanged.
- No existing tests should break; AMI tests are additive.

### 19.3 Rollback

- Phase 1–2: Remove new module imports; `ami_state.json` is gitignored and can be deleted.
- Phase 3: `index.html` is tracked; revert file content (no git reset/checkout/clean/revert/commit/push per constraints).
- Phase 4: Remove `ModelIntentResolver` call from `NeonHandler`.
- No git reset/checkout/clean/revert/commit/push per project constraints.

### 19.4 Acceptance criteria (per phase)

- Phase 1: Registries construct from existing config without error; no credential values in `ami_state.json`.
- Phase 2: `ask()` and `stream()` use same ranked winner; `last_response_meta` has actual identity; one `MODEL_COMPLETED` per request.
- Phase 3: UI displays active model, scope, capabilities, health; no keys shown.
- Phase 4: Model commands handled deterministically; no VibeCoder/browser/filesystem/provider-setup invocation.
- Phase 5: 25 regression tests pass; mocks for external providers; no paid inference.
- Phase 6: Live Windows verification passes; no secret exposure in logs/UI.

---

## 20. Testing strategy

### 20.1 Test categories

| Category | Target | Count (approx) |
|---|---|---|
| Unit | Registries, capability manager, selection manager, routing intelligence, performance tracker, intent resolver | 10 |
| Integration | `ask()`/`stream()` end-to-end with mocked providers; requested vs actual identity; fallback/retry metadata | 6 |
| Regression | 25 total AMI regression tests with mocks for external providers | 25 |
| Security | Credential redaction; no secret values in state/metadata/UI; `has_key` booleans only | 4 |
| Streaming | Ranked routing in stream; metadata; TTFT; post-chunk failure | 3 |
| UI | Model panel rendering; selection controls; no key display | 2 |
| Live Windows | Startup, registry, Ollama detection, identity, switching, routing, restrictions, fallback metadata, perf records, no secret exposure | Read-only, manual |

### 20.2 Mock rules

- External providers (Groq, OpenAI, Anthropic, OpenRouter, NVIDIA) mocked; no real API calls.
- No paid inference in any test.
- Ollama catalogue checks: read-only `GET /api/tags` only; no inference.

### 20.3 Key test scenarios

1. Registry builds from `config.PROVIDER_NAMES` + custom providers.
2. ModelProfile defaults all capabilities to UNKNOWN.
3. Operator override changes capability state.
4. Selection precedence: explicit > temporary > session > persistent > automatic.
5. Persistent does not override temporary.
6. Exact model selection preferred over provider-only.
7. Unavailable requested model → honest error, no substitution.
8. `ask()` and `stream()` use same ranked winner.
9. `last_response_meta` has actual provider/model/local/retry_count/fallback/trace_id.
10. One `MODEL_COMPLETED` per request.
11. Per-request attempt ledger (not cumulative).
12. `local_only` excludes remote providers.
13. UNKNOWN capability not selected for required capability task.
14. Streaming fallback before first chunk; no failover after first chunk.
15. No credential values in `ami_state.json` or metadata.
16. `has_key` boolean only in UI/API.
17. Retired model (nvidia-gpt-oss) marked unavailable.
18. Corrupt `ami_state.json` rebuilt safely.
19. `ModelIntentResolver` recognizes model commands; does not invoke VibeCoder/browser/filesystem/provider-setup.
20. Moving averages updated from PerfRecord.
21. Measured benchmarks not treated as guarantees (UI label).
22. Alias resolution unambiguous; ambiguity → error.
23. Fallback exhaustion → `NoModelAvailable` honest error.
24. `RoutingRequest.max_latency_ms` respected (if implemented).
25. Cross-request selection persistence (session/persistent).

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
- UI: model panel shows active model, scope, capabilities; no keys.
- No secret exposure: logs/UI contain no API key values or fragments.

---

## 21. Open decisions and assumptions

### Confirmed decisions (from user Group 1 answers)

- Q1: `config/ami_state.json`, gitignored, supplementary only, versioned, validated, rebuildable.
- Q2: Both provider-only and exact model selection; exact model preferred; unavailable → honest error.
- Q3: Three scopes; precedence explicit > temporary > session > persistent > automatic.
- Q4: Streaming uses ranked routing + full metadata; TTFT/throughput measured; no failover after first chunk.
- Q5: UNKNOWN default; operator override file; SUPPORTED/UNSUPPORTED/UNKNOWN; provenance recorded.

### Unresolved decisions (options + recommendation)

| Decision | Options | Recommendation | Trade-off |
|---|---|---|---|
| `prefer` value type | Provider name only vs full model ID | Full model ID (maps to stable_id); provider-only as fallback | Model ID is unambiguous; requires registry mapping |
| Where `ami_state.json` lives | `config/` vs `data/` | `config/` (with other config) | Consistent location; gitignored |
| Performance window size | Fixed N vs time-based | Fixed N (last 50 measurements) | Simpler; time-based more accurate but complex |
| Streaming TTFT on fallback | Measure vs skip | Measure only on successful first-chunk stream | Accurate when available; skipped on fallback |
| `MODEL_COMPLETED` authority | Router vs orchestrator | Router (single emission) | Removes duplicate; orchestrator still logs |
| Attempt ledger reset | Per request vs per router instance | Per request | Fixes cumulative bug; minor state management |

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
4. **Unknown capability rule:** All model capabilities default to UNKNOWN; never inferred from model name.
5. **Selection precedence:** Explicit > temporary > session > persistent > automatic; persistent never overrides temporary.
6. **Exact model selection:** Provider ID + model ID preferred; unavailable → honest error, no substitution.
7. **Streaming parity:** `stream()` uses same ranked routing as `ask()`; full identity metadata.
8. **Identity separation:** Requested and actual model identities recorded separately; `last_response_meta` from actual execution.
9. **One completion event:** Exactly one `MODEL_COMPLETED` per request (router authoritative).
10. **Per-request attempts:** Attempt ledger is per-request, never cumulative.
11. **No secrets:** `ami_state.json` and all metadata contain no credential values/fragments/hashes.
12. **Credential references only:** `ProviderProfile.credential_env_name` stores env-var names, never values.
13. **Discovered vs usable:** Catalogue entries separate from configured/verified/unavailable/currently usable.
14. **Unavailable models accurate:** Groq `llama-3.1-8b-instant`, NVIDIA gpt-oss (retired), omniroute-glm (refused) marked unavailable.
15. **Measured benchmarks:** Ollama tok/s values in `ami_state.json` labeled as measured, not guaranteed.
16. **UI:** Model panel shows active model, scope, capabilities, health, performance; no keys shown.
17. **Intent handling:** Model commands deterministic; no VibeCoder/browser/filesystem/provider-setup invocation.
18. **Tests:** 25 regression tests pass; mocks for external providers; no paid inference; Ollama read-only GET only.
19. **Live verification:** Windows startup, registry, Ollama detection, identity, switching, routing, restrictions, fallback metadata, perf records, UI, no secret exposure — verified on actual machine.
20. **Reports:** `ALAN_MODEL_INTELLIGENCE_ARCHITECTURE_REPORT.md`, `ALAN_MODEL_INTELLIGENCE_IMPLEMENTATION_REPORT.md`, `ALAN_MODEL_INTELLIGENCE_TEST_REPORT.md` written; incomplete live verification reported honestly.
21. **No repo mutations:** No git reset/checkout/clean/revert/commit/push; no `.env` changes; no credential rotation.
22. **Migration separate:** Inline custom-provider key and `_SECRET_ENV_NAMES` gaps documented as separate workstream; not implemented in AMI.

---

## Implementation and migration phases diagram

```mermaid
gantt
    title AMI Implementation Phases
    dateFormat  YYYY-MM-DD
    section Phase 1 - Registries + state
    ProviderRegistry : 1d
    ModelRegistry : 1d
    CapabilityManager : 1d
    SelectionManager : 1d
    ami_state.json schema : 0.5d
    section Phase 2 - Routing + identity
    RoutingIntelligence wiring : 1d
    Requested vs actual identity : 0.5d
    One MODEL_COMPLETED : 0.5d
    section Phase 3 - UI
    Model panel controls : 1d
    Selection scope display : 0.5d
    No-key display : 0.5d
    section Phase 4 - Intents
    ModelIntentResolver : 1d
    Conflict resolution : 0.5d
    section Phase 5 - Tests
    25 regression tests : 2d
    Security + streaming tests : 1d
    section Phase 6 - Live verification
    Windows live verification : 1d
    Reports written : 1d
```

---

**End of specification.** This document is a draft pending review. No implementation begins until approved.

File: `C:\work\Alan\ALAN_MODEL_INTELLIGENCE_DESIGN_SPEC.md`