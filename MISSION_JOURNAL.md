# Mission Journal: ALAN Negated Intent & Memory Tool Routing Remediation

## Started: 2026-11-20
## Status: IN PROGRESS

## Root Causes Identified

### Defect 1: Negated VibeCoder invocation (CRITICAL)
- **File:** `src/alan/core/planner.py`, lines 215-217
- `_VIBECODER` regex matches `\bvibecoder\b` anywhere including negative contexts
- "Do not use VibeCoder" → matches → activates VibeCoder (BUG)
- "Never invoke VibeCoder" → matches → activates VibeCoder (BUG)
- "Use VibeCoder to inspect this project" → matches → activates VibeCoder (correct)
- Fix: Add negation detection before activating VibeCoder

### Defect 2: Memory tool routing (HIGH)
- **File:** `src/alan/core/orchestrator.py`, lines 82-147 (`_CAPABILITY_HANDLERS`)
- No entries for `"memory.remember"` or `"memory.search"`
- **File:** `src/alan/core/planner.py`, lines 1200-1216
- Planner generates steps with actions `"remember"` and `"recall"` (NOT `"memory.remember"` / `"memory.search"`)
- These actions are NOT in `_CAPABILITY_HANDLERS` or `_SOFT_STEPS` → treated as broken
- Fix: Add mappings to `_CAPABILITY_HANDLERS` and update planner step actions

## Fix Plan

### Fix 1: Negated VibeCoder
1. Add `_VIBECODER_NEGATION` regex to detect "do not vibecoder", "never vibecoder", "don't vibecoder", etc.
2. In planner's `plan()` method, check negation BEFORE `_VIBECODER.search(text)`
3. If negated, skip VibeCoder activation entirely

### Fix 2: Memory tool routing
1. Add `"memory.remember": "memory.remember"` and `"memory.search": "memory.search"` to `_CAPABILITY_HANDLERS` in orchestrator.py
2. Update planner to generate steps with `"memory.remember"` and `"memory.search"` actions instead of `"remember"` and `"recall"`

## Tests to Add
1. "Do not use VibeCoder" never selects VibeCoder
2. "Never invoke VibeCoder" never selects VibeCoder
3. "Do not use VibeCoder; use memory.remember" selects only memory.remember
4. Explicit positive VibeCoder request can still select VibeCoder
5. Memory-save request selects memory.remember
6. Successful memory persistence reported accurately
7. Failed memory persistence never produces success message
8. VibeCoder execution reports cannot contaminate unrelated responses

## Completed Fixes
(none yet)

## Test Results
- Baseline: 1358 passed, 0 failed