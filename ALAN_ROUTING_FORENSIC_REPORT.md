# ALAN ROUTING FORENSIC REPORT

**Repository:** `C:\work\Alan`  
**Investigation date:** 2026-11-20  
**Report file:** `C:\work\Alan\ALAN_ROUTING_FORENSIC_REPORT.md`  
**Evidence base:** Source code inspection of `C:\work\Alan/src/alan/`

---

## 1. EXECUTIVE SUMMARY

Two distinct root causes were identified for the recurring orchestration failures:

| ID | Severity | Issue | Root Cause | Confidence |
|----|----------|-------|------------|------------|
| R-1 | CRITICAL | Negated VibeCoder invocation | `_VIBECODER` regex matches "vibecoder" anywhere including negative contexts like "Do not use VibeCoder". No negation detection before activation. | High |
| R-2 | HIGH | Memory tool routing | `_CAPABILITY_HANDLERS` in orchestrator.py has no entries for `"memory.remember"` or `"memory.search"`. Planner generates steps with actions `"remember"` and `"recall"` which are not in `_CAPABILITY_HANDLERS` or `_SOFT_STEPS`, so they're treated as broken capabilities. | High |

---

## 2. ROOT CAUSE ANALYSIS

### R-1: Negated VibeCoder invocation

**Location:** `src/alan/core/planner.py`, lines 215-217

**Evidence:**
```python
_VIBECODER = re.compile(
    r"\b(vibecoder|vibe ?coder|my coding agent|use the coder)\b", re.I
)
```

This regex matches `\bvibecoder\b` anywhere in the text, including in negative contexts:
- "Do not use VibeCoder" → matches "vibecoder" → activates VibeCoder
- "Never invoke VibeCoder" → matches "vibecoder" → activates VibeCoder

**Flow:** At line 1315 of `planner.py`:
```python
if _CODING.search(text) or _VIBECODER.search(text) or _CODE_READ.search(text):
```
This triggers the VibeCoder delegation path whenever "vibecoder" appears anywhere in the text, regardless of negation words like "do not", "never", "don't".

**Why VibeCoder runs even when prohibited:**
The planner generates VibeCoder steps based purely on regex matching. There is no mechanism to detect negations ("do not", "never", "don't") before activating VibeCoder. The permission gate (`allowed_tools`) is checked later in `_execute_step` (orchestrator.py line 911), but by then the plan already contains VibeCoder steps.

**Trigger conditions:**
- "Do not use VibeCoder" → matches `_VIBECODER` → activates VibeCoder
- "Never invoke VibeCoder" → matches `_VIBECODER` → activates VibeCoder
- "don't use VibeCoder" → matches `_VIBECODER` → activates VibeCoder

**Result contaminates final response:** Yes — `_execute_step` appends VibeCoder output to observations (line 932), and `_render` (orchestrator.py line 947+) formats it into the model's prompt, which appears in the final answer.

---

### R-2: Memory tool routing

**Location:** `src/alan/core/orchestrator.py`, lines 82-147 and `src/alan/core/planner.py`, lines 1200-1228

**Evidence:**
- `_CAPABILITY_HANDLERS` (orchestrator.py lines 82-147) maps plan actions to tool names. It includes `"memory.search"` is NOT present, `"memory.remember"` is NOT present.
- Planner's memory intent (planner.py lines 1200-1216) generates steps with actions `"recall"` and `"remember"`:
  ```python
  steps = [
      Step("recall", "Check what is already known", {"query": text}, RiskLevel.SAFE),
      Step("remember", "Store the new fact", {"text": text}, RiskLevel.LOW_RISK),
  ]
  ```
- `_execute_step` (orchestrator.py line 901): `handler = _CAPABILITY_HANDLERS.get(step.action)` → returns `None` for `"remember"` and `"recall"`
- Since `"remember"` and `"recall"` are NOT in `_SOFT_STEPS` either, they fall through to the `broken` case (line 905-908):
  ```python
  broken.append(
      (f"step:{step.action}", f"no tool provides the '{step.action}' capability")
  )
  return False
  ```

**Result:** When a user says "Save this test fact to long-term memory", the planner generates a `remember` step, `_execute_step` can't find a handler for it, marks it as broken, and Alan reports that it has no tool to write to memory. The `memory.remember` tool IS registered in the tool registry (standard.py line 350) but is never mapped in `_CAPABILITY_HANDLERS`.

---

## 3. SUSPECTED CAUSES (UNVERIFIED)

1. The planner's `_VIBECODER` regex may match "vibecoder" in other negative constructions beyond "do not"/"never"/"don't".
2. The `memory.remember` tool IS registered (standard.py line 350) but was never mapped in `_CAPABILITY_HANDLERS` — an oversight.
3. The planner's memory steps use action names `"remember"` and `"recall"` which don't match any tool name mapping.

---

## 4. BASELINE TEST RESULTS

| Suite | Result |
|-------|--------|
| Full test suite | 1358 passed, 208 subtests, 0 failed |

All tests pass before modifications. This baseline will verify no regressions are introduced.
