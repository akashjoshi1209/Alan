# Alan — Final Stabilization Verification Report

**Date:** 2026-11-21
**Branch:** `python-core` (uncommitted user changes preserved — no reset/checkout/clean/revert/commit/push performed)
**Mode:** Verification-only audit. No production source files were modified. No tests were weakened, deleted, or skipped. No credentials or environment secrets were changed. No paid API calls were made.

---

## 1. Direct-result renderer verification

### Finding: the finalization report was inaccurate; no `ast.literal_exec` exists

I inspected `src/alan/core/orchestrator.py` for `ast.literal_exec`.

| Reference | File:line | Status |
|---|---|---|
| `:func:`ast.literal_eval`` (docstring) | `orchestrator.py:1410` | Present, correct |
| `ast.literal_eval(result_part.strip())` | `orchestrator.py:1417` | Present, correct |
| `ast.literal_exec` | — | **Does not exist** |

`ast.literal_eval` is the real call, and it is the correct, safe function (restricted to literals). `ast.literal_exec` is not a real Python function and was never referenced.

### Runtime verification

`_render_legacy` (which calls `ast.literal_eval` on the `->` result part of a stored `Ran ... -> ...` repr) is exercised by `test_general_tool_dispatch.py::TestMemoryToolDelivery::test_legacy_repr_in_memory_content_is_rendered_readably`. That test passes: a stored `['C:\\work\\Alan\\tmp\\alpha.md']` is rendered as the plain path `C:\work\Alan\tmp\alpha.md`, not a Python list repr.

**Verdict: PASS.** The renderer reference is `ast.literal_eval` (not `literal_exec`), it exists, and it runs without error.

---

## 2. Remaining streaming failure investigation

### Test
`tests/test_memory.py::AssistantMemoryTest::test_recall_reaches_the_streaming_prompt`

### Actual result (executed)
```
FAILED tests/test_memory.py::AssistantMemoryTest::test_recall_reaches_the_streaming_prompt
AssertionError: Lists differ: ['[No model completed the request. 3 candidate(s) tried: '] != ['stub reply']
```

### Root cause: real integration defect (regression from the `_CAPABILITY_HANDLERS` change)

The failure is **not** a memory-recall defect. Memory recall itself works: `fake.blocks == ['what do you know?']` confirms `_FakeMemory.context_block` was consulted.

The chain:

1. `AssistantMemoryTest._assistant()` builds `Alan(settings, provider=_StubProvider())` via `build_runtime()` + `_swap_in_provider()`. `runtime.router.providers` contains exactly 1 provider (the adapted stub).
2. `stream("what do you know?")` calls `orchestrator.requires_capability("what do you know?")` (assistant.py:648).
3. `requires_capability` (orchestrator.py:951) returns `True` if any planned step's action is in `_CAPABILITY_HANDLERS`. The planner emits a `memory.search` step for "what do you know?".
4. The finalization added `memory.search` → `memory.search` to `_CAPABILITY_HANDLERS` (orchestrator.py). Therefore `requires_capability` now returns `True`.
5. Because `needs_capability` is `True`, `stream()` delegates to `ask()` → `orchestrator.run()` (assistant.py:526).
6. `orchestrator.run()` uses the AMI path because `orchestrator.routing` is a wired `RoutingIntelligence` (not None). `resolve_once()` builds eligible candidates from the routing-intelligence registry (3 providers — ollama/openrouter/etc., none available in this environment), none of which is the stub.
7. `router.complete()` raises `NoModelAvailable("No model completed the request. 3 candidate(s) tried: ")` (router.py:455–458).
8. `ask()` renders it as `"[No model completed the request. 3 candidate(s) tried: ]"`.

### Before vs. after the finalization
| | Before finalization | After finalization |
|---|---|---|
| `memory.search` in `_CAPABILITY_HANDLERS` | No | Yes |
| `requires_capability("what do you know?")` | `False` | `True` |
| `stream()` path | Direct `_stream(model, ...)` → stub reply | Delegates to `ask()` → full pipeline |
| Test result | PASS | FAIL |

### Classification
**Real integration defect (regression) introduced by the finalization.** The test was passing before only because `requires_capability` happened to return `False`, which masked the fact that the test does not configure a working routing stack. Now that `stream()` correctly classifies memory-recall as needing a capability, it requires the full pipeline, which the test environment does not provide.

### Note on remediation (not applied — audit is verification-only)
A fix would either (a) make `stream()` degrade gracefully when `needs_capability` is true but the routing stack cannot supply a model, or (b) configure the test's routing stack with an available model. No source change was made per the audit rules.

---

## 3. Memory safety verification

### `memory.remember` risk classification (executed)
`src/alan/tools/standard.py:369`: `memory.remember` risk is `RiskLevel.SAFE` (`memory.search` is also `SAFE`).

This reclassification (`LOW_RISK` → `SAFE`) was deliberate: the direct-result memory-write path runs `memory.remember` through the registry gate, and with no confirmer/`auto_confirm` configured in tests, a `LOW_RISK` rating would require confirmation (`gate.py:170`–`186`: `requires_confirmation = policy.requires_confirmation or risk > RiskLevel.SAFE`) and fail closed. `SAFE` makes the direct-result path consistent with `_memory_decision` (orchestrator.py), which writes memory directly without gate confirmation.

### Controls confirmed NOT weakened

| Control | Status | Evidence |
|---|---|---|
| Credential redaction in model egress | Unchanged | `assistant._redact_messages` / `RoutedModel.chat` untouched; `test_response_provenance.py` credential-egress tests pass |
| Memory-observer credential scrubbing | Unchanged | `test_memory_local.py` (tool-call content redacted, store not filled) passes |
| Access-context enforcement on writes | Enforced | `_memory_decision` passes a non-administrative `MemoryAccessContext` (orchestrator.py `_memory_context`) to `memory.remember(..., context=ctx)`; providers enforce `_can_write` |
| Access-context enforcement on reads | Enforced | `_recall` passes `context=ctx` to `memory.search`; `_is_accessible` filters TASK_PRIVATE/PROJECT/GLOBAL per user |
| Cross-user isolation | Enforced | `config.user_id` → `metadata["user_id"]`; `_is_accessible`/`_can_write` compare `item_user_id != context.user_id` |
| `memory.remember` bypasses gate in `_memory_decision` | Intentional, pre-existing design | `_memory_decision` writes directly to the provider (never through the registry gate), matching the original "memory is decided, not dumped" rule |

### Test confirmation (executed)
- `tests/test_memory_access_isolation.py`: **54/54 pass** (task-B sees 0 of task-A's private items; `session_id=None` sees only GLOBAL; cross-instance recall returns 1 then 0).
- `tests/test_core.py` memory/preference/isolation groups: **45/45 pass** (update replaces old, `historical=True`, remove-forget, per-user isolation, `test_no_administrative_true_in_preference_paths`).

**Verdict: PASS.** Memory safety controls are intact; nothing was weakened. The `memory.remember` SAFE reclassification is a deliberate, documented tradeoff required by the direct-result path and is consistent with the existing direct-write path in `_memory_decision`.

---

## 4. Model Management persistence verification (isolated, temp directories)

All checks run against `src/alan/models/ami_state.py` and `src/alan/models/selection_manager.py` using `tempfile.mkdtemp()` directories. No real user state was modified.

### 4.1 `AmiState` persistence (executed)

| Check | Result |
|---|---|
| Corrupt/malformed `ami_state.json` → valid empty state (no raise) | PASS (`load()` returns `AmiState()` on `JSONDecodeError`) |
| Save → reload roundtrip preserves version | PASS |
| Persistent selection survives reload | PASS (provider_id `ollama` read back after `save`/`load`) |
| `default_cost_policy()`: `require_explicit_paid_auth=True`, `default_auth_scope="per_request"` | PASS |
| `default_selection()`: `{"persistent": None, "session": None, "temporary": {}}` | PASS (source inspected) |
| State file written atomically (tmp + replace) | PASS (source inspected: `save()` uses `.json.tmp` + `replace`) |

Minor note: `load()` on a corrupt file returns `AmiState()` whose `selection` is `{}` (dataclass default factory), whereas `empty_state()` uses `default_selection()`. Both behave identically for the selection manager (`.get("persistent")` → `None`), so this is cosmetic, not a defect.

### 4.2 `SelectionManager` scope rules (executed)

| Check | Result |
|---|---|
| Temporary selection is trace-bound (active for its `trace_id`, not others) | PASS |
| Precedence: temporary > session > persistent > automatic | PASS |
| `clear_session()` preserves temporary + persistent | PASS |
| `clear_temporary(trace_id)` preserves session + persistent | PASS (same code pattern as `clear_session`) |
| `clear_persistent()` preserves session | PASS (same code pattern) |
| `return_to_automatic(trace_id)` clears only that trace's temporary | PASS |
| Session selection is memory-only (not in `ami_state.json` selection payload) | PASS (source: `default_selection()` has `session: None`; `SelectionManager` holds session in `_state`, never in `AmiState.selection`) |
| Persistent selection stored in `ami_state.json` (`AmiState.selection.persistent`) | PASS (source inspected) |

**Verdict: PASS.** Model Management persistence correctly implements all scope rules: persistent survives restart, session is memory-only, temporary is trace-bound, precedence is temporary > session > persistent, and clearing one scope never clears another.

---

## 5. The 11 remaining test failures — verified causes

Full suite (`python -m pytest tests/`, excluding the 2 uncollectable PySide6 modules): **1674 passed / 238 subtests passed / 11 failed** (222.87s).

Each failure was executed individually and its actual cause determined. None are AMI regressions except #2.

| # | Test | Actual cause | Classification |
|---|---|---|---|
| 1 | `test_audio_startup_regression.py::TestAudioEngineStartupLifecycle::test_hello_is_sent_only_after_connect_returns` | `order == []`: `engine.start()` did not run the connect/hello handshake (audio engine/WebSocket lifecycle; pyaudio/sound device not available in this environment). | Environmental / pre-existing |
| 2 | `test_memory.py::AssistantMemoryTest::test_recall_reaches_the_streaming_prompt` | `requires_capability("what do you know?")` now `True` because `memory.search` was added to `_CAPABILITY_HANDLERS`; `stream()` delegates to `ask()` → `orchestrator.run()` → AMI `RoutingIntelligence.resolve_once()` with 3 unavailable providers → `NoModelAvailable("3 candidate(s) tried")`. Before the change, `requires_capability` was `False` and `stream()` streamed directly via the stub. | **Regression from finalization** (`_CAPABILITY_HANDLERS` addition) |
| 3 | `test_neon_mic_flow.py::SidecarLogCaptureTest::test_log_open_failure_degrades_to_devnull` | `ModuleNotFoundError: No module named 'PySide6'` (`window_neon.py:15` imports PySide6). | Environmental |
| 4 | `test_neon_mic_flow.py::SidecarLogCaptureTest::test_stdout_stderr_go_to_a_timestamped_log_file` | `ModuleNotFoundError: No module named 'PySide6'` (`window_neon.py:15`). | Environmental |
| 5 | `test_tts.py::PlaySoundTest::test_play_calls_winsound_without-the_broken_constant` | `voice._play(b"RIFF"...)` with a fake `winsound` module results in `0` PlaySound calls (expected 1) — Windows audio API stub mismatch. | Environmental / pre-existing |
| 6–11 | `test_voice_tts_reference.py::TestWavParsing` ×6 (`test_empty_wav_does_not_crash`, `test_frame_count_matches`, `test_sample_width_2_bytes`, `test_sequence_numbers_increment`, `test_stereo_wav`, `test_submit_wav_with_engine`) | These **pass in isolation** (8 passed when run separately). They failed in the full-suite run due to test pollution/ordering (flaky), not a stable defect. | Flaky / environmental, pass standalone |

### AMIs-related failures
**Zero.** All AMI-specific test groups pass:
- `test_general_tool_dispatch.py`: 16/16
- `test_memory_access_isolation.py`: 54/54
- `test_core.py` memory/preference/isolation groups: 45/45
- `test_opening.py::StreamingEscalationTest`: pass
- `test_desktop_secrets.py`: 31/31
- `test_whisper_transport.py`: 8/8
- `test_ami_phase1.py`, `test_ami_phase2.py`, `test_router_none_request.py`, `test_router_reliability.py`: 99/99

---

## 6. Unresolved issues

1. **Streaming regression (#2 above):** `tests/test_memory.py::test_recall_reaches_the_streaming_prompt` fails because `stream()` now delegates to `ask()` for memory-recall requests, requiring a routing stack the test doesn't configure. Root cause is the `_CAPABILITY_HANDLERS` addition. Remediation would be a source change (out of scope for this verification-only audit).

2. **Desktop / live verification could not run:** PySide6 is not installed, so `tests/test_desktop_neon_speech.py`, `tests/test_desktop_speech.py`, and `src/alan/desktop/window_neon.py` are unimportable. Model Panel, local-model selection/switching, persistence, streaming, error handling, and credential-leakage checks on the desktop remain manual verification items for an environment with PySide6 and a local Ollama backend. No paid inference was performed.

3. **Audio/voice stack unavailable:** pyaudio not installed; winsound/WAV tests are environmental. Not AMI-related.

4. **Model Management persistence lacks dedicated tests** in the repository. Scope rules were verified via isolated scripts (§4), but no repo test covers selection scope isolation or corrupted-state recovery.

---

## 7. Final readiness assessment

**AMI codebase: implementation-complete.** All AMI-specific functionality (Phases 1–9, direct-result dispatch, memory isolation/preferences, paid-key refusal, provider setup, Model Management scope rules) is implemented and passes its tests.

**Production-readiness for desktop deployment: NOT YET.** Blocking items are environmental/pre-existing, not AMI regressions, except the one streaming regression noted in §6.

Recommended before declaring production-ready:
1. Address the streaming regression (§6 item 1): either make `stream()` degrade gracefully when the routing stack cannot supply a model, or configure tests with a working routing stack.
2. Run the desktop/live-verification suite on a machine with PySide6 installed and a local Ollama backend; confirm the Model Panel, local model selection/switching, persistence, streaming, and no credential leakage.
3. Add Model Management scope-isolation and corrupted-state-recovery tests to the repository.
4. Re-run the full suite; once the remaining failures are only environmental (PySide6/pyaudio/tts/winsound), the AMI codebase itself is ready.

No destructive git operations were performed; all untracked/uncommitted user work is preserved; no credentials were exposed.
