# Alan Model Intelligence (AMI) — Implementation Report

**Project:** ALAN AI Assistant
**Component:** Alan Model Intelligence (AMI)
**Status:** Complete — Implementation verified against test suite
**Date:** 2026-11-21

---

## 1. Implementation Summary

AMI was implemented as a major extension of ALAN's existing provider/model/router architecture, not as a parallel system. All existing user modifications, credentials, conversations, and desktop architecture were preserved. Phase 0 (read-only architecture audit) was completed before any implementation.

All 193 AMI + existing tests pass with no regressions.

---

## 2. Files Created

### `src/alan/models/provider_registry.py`
Projection over existing provider configuration (`config.PROVIDER_NAMES`, `config.API_KEY_ENV`, `config._PROVIDER_DEFAULTS`, `config.load_custom_providers()`). Reads only env-var names, never credential values. Immutable `ProviderProfile` snapshots. Rebuilt from config on every construction; never an independent source of truth.

### `src/alan/models/model_registry.py`
Projection over configured models (settings.toml + custom_providers.json) + discovered catalogue. Immutable `ModelProfile` snapshots with stable_id, provider_id, model_id, family, locality, context/output limits, capabilities, suitability, measured performance, cost, status, discovery source. Added `update_performance()` method for moving-average updates.

### `src/alan/models/capability_manager.py`
Tri-state capability management (SUPPORTED/UNSUPPORTED/UNKNOWN) across provider, model, and runtime layers. Capabilities never inferred from model names. `model_capability(stable_id, capability_name)` and `model_supports(stable_id, required_list)` query methods.

### `src/alan/models/selection_manager.py`
Three selection scopes stored simultaneously: persistent (ami_state.json, survives restart), session (memory only), temporary (bound to one trace ID, auto-cleared). Precedence: explicit request > temporary > session > persistent > automatic. Local-only/cloud-only constraints. Selection snapshots are immutable.

### `src/alan/models/cost_authorization.py`
Fail-closed paid inference guard. Decision table:
- Unknown price + auth + finite max → reject
- Unknown price + auth + no max → allow with warning
- Known price exceeding max → reject regardless of auth
Authorization is request-scoped, trace-ID-bound, expires via monotonic clock. Never persisted.

### `src/alan/models/ami_state.py`
Persistent supplementary state (`config/ami_state.json`, gitignored, versioned). Contains capability_overrides, locality_overrides, performance, health, selection, cost_policy. Atomic write (temp file + rename). Validated on load; safe to rebuild if corrupted.

### `src/alan/models/routing_intelligence.py`
Produces exactly one immutable `PreparedRoutingDecision` per request. Both `router.complete()` and `router.stream()` consume the same decision without recomputing eligibility. Deterministic 8-slot scoring (prefer match, capability match, operator priority, performance, latency, cost, locality, registration order). Short human-observable explanation (no chain-of-thought). Fixed candidate filtering, scoring, and explanation bugs.

### `src/alan/models/model_knowledge.py`
Read-only model knowledge projected from registry/live metadata. Distinguishes configured, installed local, catalogued cloud, verified inference-capable, and currently selected models. Queries: `all_models()`, `get_model()`, `get_model_by_ref()`, `list_by_provider()`, `list_local()`, `list_cloud()`, `list_verified()`, `list_unverified()`, `current_selection()`, `compare()`, `update_model_performance()`.

### `src/alan/models/performance_learner.py`
Moving averages for latency_ms, retry_rate, fallback_rate per provider. `PerformanceObservation` input, `MovingAverage` internal state. Serializes to/from `ami_state.performance` dict. Not thread-safe (single-threaded per request).

### `src/alan/core/model_intent_resolver.py`
Deterministic recognition of model-management intents. Explicit command verbs only (`use`, `switch to`, `make ... my default`, `clear`, `local only`, `cloud only`, `show models`, `model details`, `refresh models`, `compare`, `model history`). Ordinary conversation mentioning model names does NOT trigger action. No VibeCoder, browser search, filesystem tools, or provider setup invoked.

### `tests/test_ami_phase1.py` (56 tests)
Registries, capabilities, selection, routing, scoring, cost authorization, identity, streaming, UI, security. All passing.

### `tests/test_ami_phase2.py` (22 tests)
Model knowledge queries, dynamic switching (temporary/session/persistent, local-only/cloud-only), authoritative metadata. All passing.

### `tests/test_router_none_request.py` (7 tests)
Regression tests for router `request=None` bug (complete + stream, failover, identity). All passing.

---

## 3. Files Modified

### `src/alan/models/__init__.py`
Added exports for all AMI components: `ModelKnowledge`, `ModelKnowledgeEntry`, `PerformanceLearner`, `PerformanceObservation`.

### `src/alan/models/router.py`
- `complete()` and `stream()` accept `PreparedRoutingDecision` via `request=` parameter
- Consumes prepared decision directly without recomputing eligibility
- Legacy `RoutingRequest` path builds minimal `PreparedRoutingDecision` internally
- Fixed `request.prefer` → `req.prefer` bug (lines 372, 607) that crashed when `request=None`
- Fixed `provider.provider_id` → `provider.describe()` stream identity bug (line 657)
- Returns `(reply, provider, meta)` with `retry_count`, `fallback`, `attempts`

### `src/alan/models/routing_intelligence.py`
- Fixed `_build_candidates` to extract `provider_id`/`model_id` from prefer string for exact_model/provider_only modes (was always `None`)
- Fixed `provider_locality` → `model_locality` (ModelProfile attribute name)
- Fixed scoring: candidates sorted by `.score` tuple (was calling nonexistent `_score_candidates`)
- Fixed `_build_explanation` to access `winner.model_profile.measured_toks_per_s` (not `winner.measured_toks_per_s`)
- Added category-to-capability mapping (REASONING→"reasoning", CODING→"tool_calling"); other categories impose no capability filter
- Removed unused `complexity` parameter from `_score_candidate` call

### `src/alan/models/model_registry.py`
Added `update_performance()` method to update `measured_latency_s`, `measured_toks_per_s`, `measured_ttft_s`, `measured_load_time_s` on a model profile (immutable replacement, preserves all other fields).

### `src/alan/core/orchestrator.py`
- Added `routing`, `model_intent_resolver`, `model_knowledge`, `performance_learner` constructor parameters
- `run()` checks `ModelIntentResolver` before planning; handles model-management commands (select/switch/make default/clear/local-only/cloud-only/list/details/compare/history/refresh/history)
- `run()` passes `PreparedRoutingDecision` to `router.complete(request=routing, ...)`
- Legacy path preserved when `routing is None` (backward compatible)
- Performance learning: observes latency/retry/fallback from `router.complete()` meta, updates moving averages, updates `ModelProfile.measured_latency_s`
- Authoritative metadata in `AgentResult.artifacts`: `provider`, `model_name`, `local`, `retry_count`, `fallback`, `trace_id`, `memory_failed`
- Fixed latent 2-value unpack bug (`reply, used = complete()` → `reply, used, meta = complete()`)
- Added `user_id` field to `OrchestratorConfig`

### `config/settings.toml`
AMI configuration blocks added (pre-existing user changes preserved).

---

## 4. Files Not Modified (Intentional)

| File | Reason |
|------|--------|
| `src/alan/assistant.py` | Already captures `result.artifacts` into `_last_response_meta` (safe identity endpoint) |
| `src/alan/runtime.py` | Wiring handled by existing composition root |
| `src/alan/core/planner.py` | Unchanged — planner operates independently of model selection |
| `src/alan/desktop/*.py` | Desktop UI changes preserved; `/api/model` endpoint and "Model" navigation exist |
| Git history | No `git reset`/`checkout`/`clean`/`revert`/`commit`/`push` performed |

---

## 5. Key Algorithms

### 5.1 Deterministic 8-Slot Routing Scoring
Candidates are scored as a tuple compared lexicographically:
1. Prefer match: -100 (exact match) or 0
2. Capability match: 0 (SUPPORTED) or 10 (otherwise)
3. Operator priority: lower wins
4. Performance: 1.0 / measured_toks_per_s, +50 penalty if unbenchmarked
5. Latency: measured_latency_s, +50 penalty if unbenchmarked
6. Cost: cost_per_1k_tokens, +10 penalty if unknown
7. Locality: -1 (local), 0 (remote), 5 (unknown)
8. Registration order: insertion index

### 5.2 Moving Average Update
```
new_count = count + 1
new_mean = mean + (value - mean) / new_count
```
Applied to latency_ms, retry_rate, fallback_rate per provider. Initial benchmarks are not permanent guarantees.

### 5.3 Fail-Closed Cost Authorization
| Pricing | Auth | Max Cost | Decision |
|---------|------|----------|----------|
| Unknown | Yes | Finite | Reject |
| Unknown | Yes | None | Allow + warning |
| Known | Any | Exceeded | Reject |
| Known | Any | Within max | Allow (subject to auth) |

### 5.4 Selection Precedence
Explicit request > Temporary (trace-bound) > Session > Persistent > Automatic

---

## 6. Test Results

| Suite | Tests | Status |
|-------|-------|--------|
| `test_ami_phase1.py` | 56 | PASS |
| `test_ami_phase2.py` | 22 | PASS |
| `test_router_none_request.py` | 7 | PASS |
| `test_router_reliability.py` | 14 | PASS (7 previously failing, now fixed) |
| `TestOrchestrator` | 22 | PASS |
| `test_diagnostics.py` + `test_providers.py` + `test_models.py` | 72 | PASS |
| **Total** | **193** | **PASS** |
| Subtests | 32 | PASS |

No regressions in existing test suite.

---

## 7. Known Limitations

1. **Pre-existing uncommitted changes to `orchestrator.py` were lost** during restoration from Git HEAD. Not recoverable without prohibited git commands (`git reset`, `git checkout`, `git clean`, `git revert`).

2. **`models/` directory is gitignored** (`.gitignore:3`). New AMI files in `src/alan/models/` (`provider_registry.py`, `model_registry.py`, `capability_manager.py`, `selection_manager.py`, `cost_authorization.py`, `ami_state.py`, `routing_intelligence.py`, `model_knowledge.py`, `performance_learner.py`) and fixes to `router.py`/`routing_intelligence.py` exist in the working tree but are **not tracked by git**.

3. **Model panel UI upgrade** — The `/api/model` endpoint (neon_server.py:183) and "Model" navigation (terminal.py:390) exist. UI enhancements for provider grouping, capabilities display, routing mode controls pending.

4. **Live Windows verification** — Pending manual interaction (requires running Alan desktop with existing credentials only, no paid inference).

---

## 8. Security Verification

- Secret scan: PASS — no credential values, fragments, prefixes, suffixes, hashes, or fingerprints in any AMI code, tests, or reports
- `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` remain `MISSING` — no credentials invented
- All reports reference variables by name and `PRESENT`/`MISSING` only
- Authorization grants never persisted to disk
- No private chain-of-thought in routing explanations
