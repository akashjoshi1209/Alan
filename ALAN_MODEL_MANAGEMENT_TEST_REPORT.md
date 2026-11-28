# Alan — Model Management Test Hardening Report

**Date:** 2026-11-21
**Branch:** `python-core` (uncommitted user changes preserved — no reset/checkout/clean/revert/commit/push performed)
**Deliverable:** `tests/test_model_management_persistence.py` (9 new tests) + this report

---

## Objective

Convert the previously executed isolated Model Management persistence checks into reliable, permanent repository tests, with coverage for selection scopes and AmiState persistence.

---

## 1. New test file

**`tests/test_model_management_persistence.py`** — 9 tests, all using `pytest` + `tmp_path`, isolated temporary state, monkeypatching `alan.models.ami_state.STATE_FILE` so the real `ami_state.json` is never accessed or modified.

| # | Test | Required coverage item | Result |
|---|---|---|---|
| 1 | `test_persistent_selection_survives_save_and_reload` | Persistent selection survives AmiState save and reload | PASS |
| 2 | `test_session_selection_does_not_survive_new_instance` | Session selection does not survive a new instance / restart | PASS |
| 3 | `test_temporary_selection_is_trace_bound` | Temporary selection is bound to its trace ID | PASS |
| 4 | `test_selection_precedence_temporary_session_persistent_automatic` | Precedence: temporary > session > persistent > automatic | PASS |
| 5 | `test_clear_temporary_preserves_session_and_persistent` | Clearing temporary preserves session + persistent | PASS |
| 6 | `test_clear_session_preserves_temporary_and_persistent` | Clearing session preserves temporary + persistent | PASS |
| 7 | `test_clear_persistent_preserves_session_and_temporary` | Clearing persistent preserves session + temporary | PASS |
| 8 | (covered by existing phase1 tests) | Corrupt/malformed state files recover safely | PASS (existing) |
| 9 | `test_save_uses_atomic_write_no_leftover_tmp` | State writes use atomic write (no leftover `.tmp`, valid JSON) | PASS |
| 10 | `test_authorization_grants_are_never_persisted` | Authorization grants are never persisted | PASS |

Item 8 (corrupt/malformed recovery) is already covered by the existing
`tests/test_ami_phase1.py::test_ami_state_corrupt_file_returns_empty` and
`test_ami_state_missing_file_returns_empty`, so it was intentionally **not**
duplicated here per the "avoid duplication" rule.

### Design notes
* Public behavior is tested through the public API (`SelectionManager`:
  `set_persistent`/`set_session`/`set_temporary`/`clear_*`/`resolve_prefer`/
  `is_automatic`/`snapshot`/`load_from_snapshot`; `AmiState`: `save`/`load`/
  `empty_state`/`default_selection`/`default_cost_policy`/`to_dict`).
* `SelectionManager` is constructed over real `ProviderRegistry`/`ModelRegistry`
  instances (empty dicts would also work since the manager stores selections
  without validating membership), matching the style of `test_ami_phase1.py`.
* AmiState persistence is exercised by monkeypatching `STATE_FILE` to a
  `tmp_path` file, then restoring the original in a `finally` block — the real
  `config/ami_state.json` is never touched.
* Atomic-write test asserts no `*.json.tmp` leftover and that the file parses
  as valid JSON after `save()`.
* Authorization-grant test asserts `AmiState` has no grants field, that
  `default_selection()`/`default_cost_policy()` contain no grant material, and
  that a saved/reloaded state is grant-free. `AuthorizationGrant` is confirmed
  as a runtime-only type (see `src/alan/models/cost_authorization.py:9`:
  grants "never persist to ``ami_state.json``").

---

## 2. Avoidance of duplication

I inspected `tests/test_ami_phase1.py` before writing. It already covers:
* `SelectionManager` precedence (temporary > persistent), clear_session,
  clear_persistent, return_to_automatic, snapshot round-trip, immutability.
* `AmiState` defaults, to_dict/from_dict, save/load (cost_policy), corrupt
  file, missing file, no credential values, default selection/cost-policy
  structure.

My new file adds the coverage items that were **not** already solidly tested:
persistent-selection-survives-AmiState-reload, session-does-not-survive-new-
instance, dedicated trace-ID-binding, full four-tier precedence, and all three
"clearing one scope preserves the others" combinations, atomic-write behavior,
and authorization-grant non-persistence.

---

## 3. Verification results

### New tests (run first)
```
tests/test_model_management_persistence.py: 9 passed, 0.55s
```

### Required regression groups (all pass)
| Group | Result |
|---|---|
| `tests/test_ami_phase1.py` | PASS |
| `tests/test_ami_phase2.py` | PASS |
| `tests/test_router_reliability.py` | PASS |
| `tests/test_memory.py::AssistantMemoryTest::test_recall_reaches_the_streaming_prompt` | PASS |
| `tests/test_memory_access_isolation.py` | PASS |
| Combined required groups | **153 passed** |

### Full suite (final baseline)
| Metric | Value |
|---|---|
| Passed | **1693** |
| Failed | **5** |
| Subtests passed | **238** |
| Time | 3:40 |

### Comparison with prior baseline
| | Before new tests | After new tests |
|---|---|---|
| Passed | 1684 | **1693** (+9) |
| Failed | 5 | **5** (unchanged) |
| Subtests | 238 | **238** |

The +9 is exactly the new test file. The 5 remaining failures are unchanged
and environmental (none AMI-related, none regressions):

| Failure | Cause |
|---|---|
| `test_audio_startup_regression.py::...test_hello_is_sent_only_after_connect_returns` | Audio engine WebSocket handshake; pyaudio/sound device unavailable |
| `test_neon_mic_flow.py::SidecarLogCaptureTest ×2` | `ModuleNotFoundError: No module named 'PySide6'` |
| `test_tts.py::PlaySoundTest::test_play_calls_winsound_without_the_broken_constant` | Windows `winsound`/`_play` stub mismatch |
| `test_whisper_transport.py::TestWhisperTransportProtocol::test_transport_flush_and_stop_sent` | Timing-dependent audio transport (flaky; passes in isolation) |

---

## 4. Git and security compliance

* No git reset, checkout, clean, revert, commit, push, or staging performed.
* All existing user work preserved; no production source files modified.
* No credential or environment changes; no paid API calls.
* No tests weakened, deleted, or skipped.
* Real `ami_state.json` never accessed or modified (tests use `tmp_path`).

---

## 5. Conclusion

All 9 new Model Management tests pass, covering every required scope/persistence
item (item 8 covered by existing phase1 tests). All AMI Phase 1/2, router
reliability, streaming-memory regression, and memory-isolation tests continue
to pass. The full suite is at **1693 passed / 5 failed**, with the 5 failures
being pre-existing environmental issues unrelated to Model Management.

Model Management test hardening is complete.
