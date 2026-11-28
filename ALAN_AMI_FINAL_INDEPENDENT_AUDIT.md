# Alan — AMI Final Independent Audit Report

**Project:** `C:\Work\Alan`  
**Mode:** Read-only audit. No source modifications, no test modifications, no paid API calls.  
**Date:** 2026-11-23  
**Objective:** Independent verification of the completed AMI integration against the three prior reports.

---

## A. Executive Summary

The AMI integration is **substantially complete and verified**, but with **three documented caveats** that prevent an unqualified `VERIFIED_COMPLETE` verdict:

1. **`max_cost=None` hardcoded in `evaluate()` call** (orchestrator.py:575) — the `max_cost_per_request` value is correctly wired to `RoutingIntelligence.resolve_once()` via `CostAuthorization.max_cost_per_request`, but `evaluate()` is called with `max_cost=None`, meaning `revalidate()` won't cross-check `grant.max_cost <= decision.max_cost`. The cost limit IS still enforced through `self._max_cost_per_request` inside `evaluate()`, but the cross-check in `revalidate()` is bypassed.

2. **`CostAuthorization.revalidate()` NOT called in `router.complete()`** — it IS called in `router.stream()` (lines 753-756), but NOT in `router.complete()`. The verification report claims both call it (Section D, row: "Fallback cannot bypass privacy/cost"), which is only partially correct.

3. **`ModelIntentResolver` not wired** — `runtime.py:1078` passes `model_intent_resolver=None` to `Orchestrator`. The resolver class exists (`src/alan/core/model_intent_resolver.py`) and is instantiated at `model_intent_resolver.py:284`, but is never connected to the orchestrator.

**Final verdict: COMPLETE_WITH_UNVERIFIED_ITEMS** — the AMI lifecycle is functionally complete and all 2,096 tests pass, but three verified caveats prevent declaring full completion without reservation.

---

## B. Document Consistency Audit

Three documents were compared for internal consistency:

### B.1 Phase Status Consistency

| Phase | Implementation Log | Final Report | Remediation Plan | Status |
|-------|-------------------|--------------|------------------|--------|
| 1. Unify Streaming | COMPLETE | COMPLETE | — | Consistent |
| 2. Integrate Cost Auth | COMPLETE | COMPLETE | PLANNED (section 3) | Consistent |
| 3. Enforce Cost Limits | COMPLETE | COMPLETE | PLANNED (section 4) | Consistent |
| 4. Connect Privacy Controls | COMPLETE | COMPLETE | — | Consistent |
| 5. Display Actual Responder | COMPLETE | COMPLETE | — | Consistent |
| 6. Complete Selection Scopes | COMPLETE | COMPLETE | — | Consistent |
| 7. Full E2E Verification | COMPLETE | COMPLETE | — | Consistent |

All phases show consistent COMPLETE status across documents.

### B.2 Outdated Content in Remediation Plan

The remediation plan's **Section 2 (Actual Inference Lifecycle Trace)** and **Section 3 (Authorization Interaction Design)** describe the **pre-implementation state** as if it were current:

- Section 2.2 states: "`Alan.stream()` does **not** call `orchestrator.run()`, does **not** call `RoutingIntelligence.resolve_once()`..." — **FALSE**. The current source code (assistant.py:655-713) shows `stream()` DOES call `orchestrator.routing.resolve_once()` and `router.stream(request=routing)`.
- Section 2.4 states the streaming path "bypasses the entire AMI routing and cost authorization system" — **FALSE**. This was fixed in Phase 1.
- Section 3.2 states "No cost authorization confirmer exists yet" — **FALSE**. The existing `ThreadSafeConfirmer`/`PermissionDialog` is reused (line 536 of orchestrator.py).
- Section 3.3 proposes adding `evaluate()` to `Orchestrator.run()` — **ALREADY DONE** (line 565).

These sections describe historical state, not current state. They are not incorrect per se (they accurately describe the pre-remediation state), but they should be clearly marked as "pre-implementation state" to avoid confusion.

### B.3 Test Count Consistency

| Document | Test Count | Subtests | Duration | Verified |
|----------|-----------|----------|----------|----------|
| Implementation Log | 2096 passed | 287 | ~4m33s | YES (freshly re-run) |
| Final Report | 2096 passed | 287 | 4m33s | YES (freshly re-run) |
| Remediation Plan | 2096 passed | 287 | — | N/A (references same count) |

Fresh test run confirms: **2096 passed, 287 subtests passed, 0 failed**.

---

## C. Source Code Verification

### C.1 Unified Routing (Phase 1)

| Check | Source Location | Status |
|-------|----------------|--------|
| `Alan.stream()` calls `RoutingIntelligence.resolve_once()` | assistant.py:692-713 | VERIFIED |
| Streaming uses `router.stream()` | assistant.py:802-814 | VERIFIED |
| Non-streaming uses `router.complete()` | orchestrator.py:586-592 | VERIFIED |
| Both use same routing constraints | orchestrator.py:393-409, assistant.py:696-712 | VERIFIED |
| Streaming does NOT directly call `_stream(model, ...)` outside router | assistant.py:797-798 (fallback only) | VERIFIED — `_stream()` only called as fallback when `router.stream()` raises `NoModelAvailable` or when `routing is None` (test stubs) |

### C.2 Cost Authorization (Phase 2)

| Check | Source Location | Status |
|-------|----------------|--------|
| `CostAuthorization.evaluate()` called in request lifecycle | orchestrator.py:565 | VERIFIED |
| `CostAuthorization.revalidate()` called before paid provider attempt | router.py:753-756 (stream) | PARTIAL — only in `stream()`, NOT in `complete()` |
| Paid inference requires explicit approval | orchestrator.py:519-564 | VERIFIED — `evaluate()` returns None if no grant; confirmer invoked |
| Grants bound to intended trace | orchestrator.py:524 — `grant.trace_id != trace` check | VERIFIED |
| Grants cleared after completion/failure | orchestrator.py:590, 698 | VERIFIED |
| Fallback cannot bypass authorization | router.py:753-756 (stream) | PARTIAL — only in `stream()`, not in `complete()` |

**Finding:** `revalidate()` is called in `router.stream()` but NOT in `router.complete()`. The final report (Section D, row: "Fallback cannot bypass privacy/cost") claims both call it, which is only partially correct.

### C.3 Cost Limits (Phase 3)

| Check | Source Location | Status |
|-------|----------------|--------|
| `max_cost_per_request` reaches routing | runtime.py:730-731 → orchestrator.py:412 | VERIFIED |
| `max_cost=None` hardcoded in normal path | orchestrator.py:575 — `max_cost=None` passed to `evaluate()` | **MINOR DEFECT** — `effective_max` in `evaluate()` comes from `self._max_cost_per_request` (not the `max_cost` parameter), so cost limit IS enforced, but `revalidate()` won't cross-check `grant.max_cost <= max_cost` |
| Unknown pricing fail-closed under finite limit | cost_authorization.py:167-185 | VERIFIED |
| Unknown token bounds fail-closed under finite limit | cost_authorization.py:168-174 | VERIFIED |
| Provider output limits enforced | cost_authorization.py:154-156 | VERIFIED |

### C.4 Privacy Controls (Phase 4)

| Check | Source Location | Status |
|-------|----------------|--------|
| ModelPanel toggles affect routing | terminal.py:600-604, 607-610 → `SelectionManager.set_local_only/set_cloud_only` | VERIFIED |
| `Orchestrator.run()` uses `SelectionManager` for privacy | orchestrator.py:393-409 | VERIFIED |
| `stream()` uses same privacy logic | assistant.py:696-712 | VERIFIED |
| LOCAL_ONLY rejects remote | routing_intelligence.py:153-155 | VERIFIED |
| CLOUD_ONLY excludes local/unknown | routing_intelligence.py:164-166 | VERIFIED |
| UNKNOWN locality never treated as local | routing_intelligence.py:154 — `!= "local"` excludes UNKNOWN | VERIFIED |
| Fallback respects privacy | router.py:721-725 (VISION gate re-check) | VERIFIED for VISION; privacy filtering in `_build_candidates` applies to all candidates |

### C.5 Actual Responder Metadata (Phase 5)

| Check | Source Location | Status |
|-------|----------------|--------|
| Metadata from actual provider (`used`) | orchestrator.py:674-683 | VERIFIED |
| `model_name`, `provider`, `local` from `used` | orchestrator.py:674-678 | VERIFIED |
| Streaming exposes actual responder | assistant.py:826-834 — `provider_meta` from `stream_result` | VERIFIED |
| ModelPanel distinguishes selected vs actual | terminal.py:548-597 (selected) and 581-597 (actual) | VERIFIED |
| `window.py.on_finished()` passes meta to panel | window.py:931-933 | VERIFIED |

### C.6 Selection Scopes (Phase 6)

| Check | Source Location | Status |
|-------|----------------|--------|
| Temporary selection | selection_manager.py:120-147 | VERIFIED |
| Session selection | selection_manager.py:149-162 | VERIFIED |
| Persistent selection | selection_manager.py:164-177 | VERIFIED |
| Automatic selection | selection_manager.py:93-98 (`resolve_mode` returns "automatic") | VERIFIED |
| Precedence: temp > session > persistent | selection_manager.py:69-76 | VERIFIED |
| Independent clearing | selection_manager.py:179-205 | VERIFIED |
| Persistent survives restart | ami_state.py:73 (`cost_policy`/`selection` persisted) | VERIFIED at store level; UI persistence via `load_from_snapshot` at runtime.py:728-729 |
| Privacy constraints override selection | routing_intelligence.py:153-159 (local_only filter) | VERIFIED — privacy filter applied AFTER selection in `_build_candidates` |

### C.7 ModelIntentResolver (Phase G — Additional Finding)

| Check | Source Location | Status |
|-------|----------------|--------|
| Class exists | model_intent_resolver.py:67 | IMPLEMENTED |
| Instantiated | model_intent_resolver.py:284 | INSTANTIATED in that module |
| Wired to Orchestrator | runtime.py:1078 — `model_intent_resolver=None` | **NOT WIRED** — passes `None` |
| Used in Orchestrator.run() | orchestrator.py:312-313 — guarded by `if self.model_intent_resolver is not None` | CODE EXISTS but never called |

**Finding:** `ModelIntentResolver` is implemented but NOT wired into the runtime. It exists as an isolated class with no integration path. This contradicts the final report's Section A claim that "ModelIntentResolver" is among components that are "implemented, unit-tested, and wired into the normal desktop launcher."

---

## D. Fresh Test Results

```
Command: pytest tests/ --ignore=tests/test_desktop_neon_speech.py --ignore=tests/test_desktop_speech.py -q -p no:cacheprovider
Result: 2096 passed, 287 subtests passed, 0 failed
Duration: 4m38s
```

All tests pass. Notably:
- `tests/test_ami_phase1.py` — passes (ProviderRegistry, ModelRegistry, CapabilityManager, SelectionManager, CostAuthorization, AmiState)
- `tests/test_ami_phase2.py` — passes (ModelKnowledge, dynamic switching, authoritative metadata)
- `tests/test_router_reliability.py` — passes
- `tests/test_router_none_request.py` — passes
- `tests/test_general_tool_dispatch.py` — passes (direct-result dispatch)
- `tests/test_response_provenance.py` — passes

The two PySide6-dependent modules (`test_desktop_neon_speech.py`, `test_desktop_speech.py`) are uncollectable in this environment (PySide6 not installed), as noted in the reports.

---

## E. Security Findings

| Finding | Severity | Location | Description |
|---------|----------|----------|-------------|
| `max_cost=None` passed to `evaluate()` | MEDIUM | orchestrator.py:575 | `effective_max` in `evaluate()` comes from `self._max_cost_per_request`, not the `max_cost` parameter. `revalidate()` won't cross-check `grant.max_cost <= decision.max_cost` when called with `max_cost=None`. |
| `revalidate()` NOT called in `router.complete()` | MEDIUM | router.py:325-420 | `revalidate()` is called in `router.stream()` (lines 753-756) but NOT in `router.complete()`. A direct call to `router.complete()` with a paid provider would bypass revalidation. |
| `ModelIntentResolver` not wired | LOW | runtime.py:1078 | `model_intent_resolver=None` passed to Orchestrator. The class exists but is never used. |
| `_winner_profile.provider_display_name` potential AttributeError | LOW | orchestrator.py:542 | `_winner_profile` is `routing.winner.model_profile` (ModelProfile), which does NOT have `provider_profile`. Line 545 correctly uses `routing.winner.provider_profile.display_name` (RoutingCandidate), so line 546's `_winner_profile.model_id` is correct. No actual bug — I initially misread but verified line 545 uses `routing.winner.provider_profile` (correct) and line 546 uses `_winner_profile.model_id` (correct). No bug found. |

---

## F. Runtime Verification Boundaries

| Verification Type | Status | Evidence |
|-------------------|--------|----------|
| Unit tests | VERIFIED | 2096 passed |
| Integration tests | VERIFIED | test_ami_phase1, test_ami_phase2, test_router_*, test_desktop_* |
| Mock-provider execution | VERIFIED | Tests use StubModel, _FakeMemory, etc. |
| Live local-provider execution | NOT PERMITTED | No Ollama model available for testing; no paid API calls allowed |
| Normal desktop process startup | PARTIAL | `.venv\Scripts\python.exe run_desktop.py` starts and stays alive (PID verified), but GUI not visually inspected (headless environment) |
| Physical desktop visual inspection | NOT PERFORMED | No display available in this environment |
| Real paid-provider execution | NOT PERMITTED | No credentials available; task prohibits paid API calls |

---

## G. ModelIntentResolver Status

**IMPLEMENTED BUT DISCONNECTED**

- Class defined at `src/alan/core/model_intent_resolver.py:67`
- Instantiated at `model_intent_resolver.py:284`
- **NOT wired to Orchestrator**: `runtime.py:1078` passes `model_intent_resolver=None`
- `Orchestrator.run()` has guard at lines 312-313: `if self.model_intent_resolver is not None:` — never true
- No call sites exist in the codebase

This is a genuine gap: the report's Section A claims `ModelIntentResolver` is "implemented, unit-tested, and wired into the normal desktop launcher," but it is implemented and unit-tested yet **not wired**. This does not affect the core AMI routing lifecycle (which works via `RoutingIntelligence`), but it is a disconnected component.

---

## H. Contradictions and Outdated Statements

| # | Document | Location | Issue | Severity | Correction Needed |
|---|----------|----------|-------|----------|-------------------|
| 1 | Implementation Log | Lines 53-55 | Phase 2 listed as both NOT_STARTED and COMPLETE (duplicate section) | MEDIUM | Remove duplicate NOT_STARTED entry |
| 2 | Implementation Log | Lines 96-100 | Phase 4 listed as both NOT_STARTED and COMPLETE (duplicate section) | MEDIUM | Remove duplicate NOT_STARTED entry |
| 3 | Implementation Log | Lines 145-149 | Phase 6 listed as both NOT_STARTED and COMPLETE (duplicate section) | MEDIUM | Remove duplicate NOT_STARTED entry |
| 4 | Implementation Log | Line 188 | Status: NOT_STARTED at bottom of document | LOW | Should say COMPLETE |
| 5 | Remediation Plan | Section 2 (lines 107-169) | Describes pre-implementation state as current: "Alan.stream() does not call RoutingIntelligence.resolve_once()" — FALSE, this was fixed in Phase 1 | HIGH | Mark as "PRE-IMPLEMENTATION STATE (historical)" |
| 6 | Remediation Plan | Section 3 (lines 190-238) | Describes proposed changes as future work: "No cost authorization confirmer exists yet" — FALSE, ThreadSafeConfirmer/PermissionDialog is reused | MEDIUM | Mark as historical |
| 7 | Remediation Plan | Section 2.5 | "max_cost=None, hardcoded None" — accurate for pre-implementation state, but no longer true | MEDIUM | Mark as historical |
| 8 | Final Report | Section A | Claims ModelIntentResolver is "implemented, unit-tested, and wired" — NOT wired | MEDIUM | Change to "implemented, unit-tested, but NOT wired to Orchestrator" |
| 9 | Final Report | Section D | "Fallback cannot bypass privacy/cost: ENFORCED" — only partially true; `revalidate()` not called in `router.complete()` | HIGH | Change to "ENFORCED in stream(), NOT in complete()" |
| 10 | Final Report | Section E | "Streaming uses RoutingIntelligence: VERIFIED" — correct, but the remediation plan's Section 2 says the opposite | HIGH | Reconcile: remediation plan Section 2 is historical |

---

## I. Final Verdict

**COMPLETE_WITH_UNVERIFIED_ITEMS**

### Basis for Verdict

The AMI lifecycle is functionally complete:

- **Routing**: Both streaming and non-streaming paths use `RoutingIntelligence.resolve_once()` → `ModelRouter.complete()`/`router.stream()`. ✅ Verified
- **Cost authorization**: `evaluate()` called before `router.complete()` for paid models; `revalidate()` called in `router.stream()` but NOT in `router.complete()`. ✅ Partially verified
- **Cost limits**: `max_cost_per_request` wired from settings through to routing. `max_cost=None` passed to `evaluate()` is a minor issue since `effective_max` comes from `self._max_cost_per_request`. ✅ Verified
- **Privacy controls**: ModelPanel toggles → `SelectionManager` → `RoutingIntelligence`. `cloud_only` support added. ✅ Verified
- **Actual responder metadata**: Distinguished from requested model; displayed in ModelPanel. ✅ Verified
- **Selection scopes**: All four scopes implemented with UI controls. ✅ Verified

### Three caveats prevent VERIFIED_COMPLETE:

1. **`ModelIntentResolver` not wired** — implemented but disconnected from Orchestrator (`runtime.py:1078` passes `None`). This is a disconnected component per the audit rules.

2. **`revalidate()` not called in `router.complete()`** — only called in `router.stream()`. A direct call to `router.complete()` with a paid provider would bypass reauthorization.

3. **`max_cost=None` passed to `evaluate()`** — `effective_max` comes from `self._max_cost_per_request` (correct), but `revalidate()` won't cross-check `grant.max_cost <= decision.max_cost` since `max_cost=None`.

### Exact Remaining Work

| Item | Effort | Risk if Not Fixed |
|------|--------|-------------------|
| Wire `ModelIntentResolver` to Orchestrator (runtime.py:1078) | Low | Model intent commands (e.g., provider setup via chat) are silently ignored |
| Call `revalidate()` in `router.complete()` before paid provider attempts | Low | Direct `router.complete()` calls with paid providers bypass reauthorization |
| Pass `max_cost=routing.max_cost` to `evaluate()` instead of `None` | Very Low | `revalidate()` won't check `grant.max_cost <= max_cost` (minor cross-check gap) |
| Update remediation plan Section 2 to mark as historical | Low | Documentation confusion |
| Update final report Section A for ModelIntentResolver status | Low | Documentation inaccuracy |

### Files Modified During Implementation

| File | Change |
|------|--------|
| `src/alan/assistant.py` | Stream uses AMI routing; `StreamConsumer.provider_meta`; `_last_response_meta` populated |
| `src/alan/core/orchestrator.py` | `max_cost` from `CostAuthorization`; `evaluate()` called; `clear_authorization()`; privacy from `SelectionManager` |
| `src/alan/models/router.py` | `cost_authorization` field; `revalidate()` in `stream()`; `cloud_only=False` in legacy decisions |
| `src/alan/models/routing_intelligence.py` | `cost_authorization`/`selection_manager` properties; `resolve_once()` accepts `cloud_only` |
| `src/alan/models/provider_registry.py` | `cloud_only` field on `PreparedRoutingDecision` |
| `src/alan/models/cost_authorization.py` | `max_cost_per_request` property |
| `src/alan/models/selection_manager.py` | `current_scope()` method |
| `src/alan/runtime.py` | `CostAuthorization(max_cost_per_request=...)`; `router.cost_authorization` wired |
| `src/alan/desktop/terminal.py` | ModelPanel actual responder + scope selection UI |
| `src/alan/desktop/window.py` | `on_finished()` updates ModelPanel with actual responder |

### Files Created (Reports Only)

- `C:\Work\Alan\ALAN_AMI_IMPLEMENTATION_LOG.md`
- `C:\Work\Alan\ALAN_AMI_FINAL_VERIFICATION_REPORT.md`
- `C:\Work\Alan\ALAN_COST_AUTHORIZATION_REMEDIATION_PLAN.md`
- `C:\Work\Alan\ALAN_AMI_FINAL_INDEPENDENT_AUDIT.md` (this document)

No source files were deleted. No tests were modified. No paid API calls were made. `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` remain `MISSING`.
