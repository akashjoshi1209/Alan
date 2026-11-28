# Alan — AMI Final Gap Remediation Report

**Project:** `C:\Work\Alan`  
**Execution mode:** Autonomous implementation  
**Objective:** Resolve the three findings from `ALAN_AMI_FINAL_INDEPENDENT_AUDIT.md`:
1. `max_cost=None` passed to `CostAuthorization.evaluate()` in orchestrator.py
2. `CostAuthorization.revalidate()` not called in `router.complete()`
3. `ModelIntentResolver` not wired to the Orchestrator

---

## Phase 1 — Cost Authorization Consistency

### Finding 1: `max_cost=None` in `evaluate()` call (orchestrator.py:575)

**Root cause:** `Orchestrator.run()` passes `max_cost=None` to `CostAuthorization.evaluate()` instead of `routing.max_cost`. While `effective_max` inside `evaluate()` correctly uses `self._max_cost_per_request`, the `revalidate()` cross-check (`grant.max_cost <= decision.max_cost`) is bypassed when `decision.max_cost` is `None`.

**Fix:** Pass `routing.max_cost` instead of `None`.

### Finding 2: `revalidate()` not called in `router.complete()`

**Root cause:** `revalidate()` is called before each paid provider attempt in `router.stream()` (lines 753-756) but NOT in `router.complete()` (lines 423-473).

**Fix:** Add `revalidate()` call before each `_try_provider()` call in `complete()`, same as in `stream()`.

### Phase 1 Implementation Plan

1. Edit `src/alan/core/orchestrator.py` line 575: `max_cost=None` → `max_cost=routing.max_cost`
2. Edit `src/alan/models/router.py`: Add `revalidate()` call before each paid provider attempt in `complete()` (mirroring `stream()` logic at lines 747-756)
3. Verify with tests

---

## Phase 2 — ModelIntentResolver Integration Decision

### Finding 3: `ModelIntentResolver` not wired

**Analysis:** The resolver class is fully implemented at `src/alan/core/model_intent_resolver.py` and instantiated at line 284 of that module. However, `runtime.py:1078` passes `model_intent_resolver=None` to `Orchestrator`. The orchestrator has handling code at lines 312-317 and 703+ that would process intents if they were non-None.

**Decision:** Wire it in. The resolver is complete, tested, and the orchestrator already has handling logic. Wiring it is low-risk because `resolve()` returns `None` for any non-command text, so normal conversation is unaffected. It does not override privacy, capability, availability, or cost constraints — those are enforced separately in routing.

### Phase 2 Implementation Plan

1. Edit `src/alan/runtime.py` line 1078: `model_intent_resolver=None` → `model_intent_resolver=model_intent_resolver`
2. Instantiate `ModelIntentResolver` before `build_runtime()` returns (similar to how other AMI components are created)
3. Add focused integration tests

---

## Phase 3 — Regression Tests

Tests to add/modify:

1. **Paid non-streaming authorization rejected without grant** — `Orchestrator.run()` with paid model and no grant → refused
2. **Paid non-streaming authorization granted** — valid grant → allowed
3. **Paid streaming authorization rejected without grant** — `router.stream()` with paid model and no grant → refused
4. **Paid streaming authorization granted** — valid grant → allowed
5. **Revalidation before every paid provider attempt** — `revalidate()` called for each candidate in fallback loop
6. **Expired grant rejection** — `ttl_seconds` expired → rejected
7. **Trace-ID mismatch rejection** — grant for trace-A, request trace-B → rejected
8. **Cost-limit enforcement** — verified bound exceeds max_cost → rejected
9. **Cancellation cleanup** — `clear_authorization()` after failure
10. **ModelIntentResolver integration** — `resolve()` returns intent for command phrases, `None` for normal chat

---

## Phase 4 — Verification

Run: `pytest tests/ --ignore=tests/test_desktop_neon_speech.py --ignore=tests/test_desktop_speech.py -q -p no:cacheprovider`

Expected: 2096+ passed, 0 failed

---

## Phase 5 — Documentation

Update all three report documents to reflect the resolved state.

---
