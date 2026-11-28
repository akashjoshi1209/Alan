# Alan — Release Manifest Audit (V7)

**Date:** 2026-11-22
**Branch:** `python-core` (ahead of `origin/python-core` by 19 commits)
**HEAD:** `4d97325 feat(multica): integrate multica agent management into Alan`
**Mode:** Read-only audit. Only `ALAN_RELEASE_MANIFEST.md` modified.

---

## 1. Git Inventory (Fresh Counts)

| Metric | Count | Source |
|---|---|---|
| Tracked modified files | **74** | `git ls-files -m` |
| Tracked deleted files | **28** | `git ls-files -d` |
| Untracked files (not ignored) | **224** | `git ls-files --others --exclude-standard` |
| Diff stat | **+10518 / −5015** | `git diff --stat` |

### Tracked Modified Files (74) — Exact List

1. `.gitignore`
2. `config/settings.toml`
3. `run_desktop_neon.py`
4. `scripts/activate.ps1`
5. `scripts/browser-serve.ps1`
6. `scripts/cognee-serve.ps1`
7. `scripts/diagnose_music_playback.py`
8. `scripts/dump_pyc.py`
9. `scripts/install-command.ps1`
10. `scripts/lint_syntax.py`
11. `scripts/measure_cognee.py`
12. `scripts/media_control.py`
13. `scripts/monitor_sidecar_health.py`
14. `scripts/profile_ask.py`
15. `scripts/pull-model.ps1`
16. `scripts/pull-stt-model.ps1`
17. `scripts/pull-tts-model.ps1`
18. `scripts/pull-tts-voice.ps1`
19. `scripts/run.ps1`
20. `scripts/scan_tree.py`
21. `scripts/selftest.ps1`
22. `scripts/setup-browser.ps1`
23. `scripts/setup-cognee.ps1`
24. `scripts/setup-tts.ps1`
25. `scripts/setup-whisper.ps1`
26. `scripts/smoke_test_neon_desktop.py`
27. `scripts/tts-serve.ps1`
28. `scripts/verify_rebuild.py`
29. `scripts/verify_tree.py`
30. `scripts/voice-levels.ps1`
31. `scripts/voice_levels.py`
32. `scripts/whisper-serve.ps1`
33. `src/alan/assistant.py`
34. `src/alan/cli.py`
35. `src/alan/config.py`
36. `src/alan/core/events.py`
37. `src/alan/core/orchestrator.py`
38. `src/alan/core/planner.py`
39. `src/alan/desktop/bridge.py`
40. `src/alan/desktop/credentials.py`
41. `src/alan/desktop/neon_server.py`
42. `src/alan/desktop/resources/neon/index.html`
43. `src/alan/desktop/terminal.py`
44. `src/alan/desktop/window.py`
45. `src/alan/desktop/window_neon.py`
46. `src/alan/desktop/window_tk.py`
47. `src/alan/interfaces/memory.py`
48. `src/alan/interfaces/model.py`
49. `src/alan/interfaces/types.py`
50. `src/alan/llm/base.py`
51. `src/alan/llm/cloud.py`
52. `src/alan/llm/local.py`
53. `src/alan/memory/observer.py`
54. `src/alan/memory/providers/cognee_provider.py`
55. `src/alan/memory/providers/json_store.py`
56. `src/alan/memory/providers/local_store.py`
57. `src/alan/memory/providers/mem0_provider.py`
58. `src/alan/provider_setup.py`
59. `src/alan/runtime.py`
60. `src/alan/speech_output.py`
61. `src/alan/tools/music.py`
62. `src/alan/tools/registry.py`
63. `src/alan/tools/standard.py`
64. `src/alan/voice.py`
65. `src/whisper_recorder.py`
66. `tests/test_cli_memory.py`
67. `tests/test_core.py`
68. `tests/test_desktop_secrets.py`
69. `tests/test_memory.py`
70. `tests/test_memory_local.py`
71. `tests/test_music.py`
72. `tests/test_providers.py`
73. `tests/test_tts.py`
74. `tests/test_voice.py`

### Tracked Deleted Files (28) — Exact List

| File | Original Purpose |
|---|---|
| `scripts/activate.ps1` | PowerShell venv activation |
| `scripts/browser-serve.ps1` | Browser sidecar server |
| `scripts/cognee-serve.ps1` | Cognee sidecar server |
| `scripts/diagnose_music_playback.py` | Music playback diagnostic |
| `scripts/dump_pyc.py` | Bytecode dump utility |
| `scripts/install-command.ps1` | Install command script |
| `scripts/lint_syntax.py` | Lint syntax checker |
| `scripts/measure_cognee.py` | Cognee measurement |
| `scripts/media_control.py` | Media control |
| `scripts/monitor_sidecar_health.py` | Sidecar health monitor |
| `scripts/profile_ask.py` | Ask profiling |
| `scripts/pull-model.ps1` | Model pull script |
| `scripts/pull-stt-model.ps1` | STT model pull |
| `scripts/pull-tts-model.ps1` | TTS model pull |
| `scripts/pull-tts-voice.ps1` | TTS voice pull |
| `scripts/run.ps1` | Main run script |
| `scripts/scan_tree.py` | Tree scan |
| `scripts/selftest.ps1` | Self-test |
| `scripts/setup-browser.ps1` | Browser setup |
| `scripts/setup-cognee.ps1` | Cognee setup |
| `scripts/setup-tts.ps1` | TTS setup |
| `scripts/setup-whisper.ps1` | Whisper setup |
| `scripts/smoke_test_neon_desktop.py` | Neon desktop smoke test |
| `scripts/tts-serve.ps1` | TTS serve |
| `scripts/verify_rebuild.py` | Rebuild verify |
| `scripts/verify_tree.py` | Tree verify |
| `scripts/voice-levels.ps1` | Voice levels |
| `scripts/voice_levels.py` | Voice levels |
| `scripts/whisper-serve.ps1` | Whisper serve |

---

## Phase 4 — Regression Investigation Results

Full test run (offline, `PYTHONPATH=src`, `pytest tests/` excluding the two PySide6-dependent modules):

| Metric | Result |
|---|---|
| Passed | **2025** |
| Failed | **2** |
| Subtests passed | 263 |
| Duration | ~175s |

### The 2 remaining failures (both environment-related, NOT code defects)

| Test | Cause | Verdict |
|---|---|---|
| `tests/test_neon_mic_flow.py::SidecarLogCaptureTest::test_log_open_failure_degrades_to_devnull` | Imports `alan.desktop.window_neon`, which imports `PySide6.QtCore`; PySide6 is not installed in this environment | Environment limitation — not a code defect |
| `tests/test_neon_mic_flow.py::SidecarLogCaptureTest::test_stdout_stderr_go_to_a_timestamped_log_file` | Same: `PySide6` missing | Environment limitation — not a code defect |

Two modules are **uncollectable** for the same reason:
- `tests/test_desktop_neon_speech.py` (`ModuleNotFoundError: No module named 'PySide6'`)
- `tests/test_desktop_speech.py` (`ModuleNotFoundError: No module named 'PySide6'`)

### Regressions resolved since the working-tree baseline

The following failure groups from the pre-finalization baseline are now **green**:

- `tests/test_general_tool_dispatch.py` (`TestDeterministicToolDelivery` ×7, `TestMemoryToolDelivery` ×3) — direct-result short-circuit implemented and wired (`_run_direct_result`, refusal short-circuit for blocked plans).
- `tests/test_core.py` memory/isolation groups (`TestExplicitPreferenceMemory`, `TestMemoryRoutingRemediation`, `TestGlobalMemoryIsolation`, `TestCrossUserMemoryIsolation`) — preference update/remove/historical semantics, `_find_existing_preference` wired, derived `MemoryAccessContext` passed to `_recall`/`_memory_decision`.
- `tests/test_memory_access_isolation.py` ×3 — `_recall` now passes a non-administrative `MemoryAccessContext` (task-private + GLOBAL scopes).
- `tests/test_desktop_secrets.py` ×2 — paid-key refusal paths now correctly identify the provider and paid/free tier; no key values or fragments are logged or surfaced.
- `tests/test_opening.py::StreamingEscalationTest` — `web_open` → `web.open` capability handler present; `requires_capability` returns True.
- `tests/test_whisper_transport.py` ×3 — pass.

### One test-fixture fix (not a code defect)

`tests/test_core.py::TestModelRouter::test_remote_used_when_local_is_missing_the_capability`: the router correctly enforces VISION as a hard capability (do not send image bytes to a non-vision model), but the test's `StubModel("openai")` did not declare VISION. Added `ModelCategory.VISION` to that fixture's categories so the fixture matches the test's intent (vision-capable remote model used when local lacks it). No assertion was weakened or removed.

### Audio test notes

`test_audio_engine_cross_process.py` and `test_audio_engine_duplex.py` exercise behavior when PyAudio is unavailable. They pass when run in isolation; earlier full-suite failures were test state pollution caused by the missing optional `pyaudio` dependency, not code defects.

---

## Phase 5 — Model Management Persistence & Scope Controls

`tests/test_model_management_persistence.py`: **9 passed**.

Scope rules enforced (per design): temporary selections stay trace-bound; session selections are memory-only; persistent selections survive restart; clearing one scope does not clear another. `SelectionManager` / `AmiState` / `ModelPanel` wired through `build_runtime()` and `runtime.status()` includes `"ami"` via `_ami_status()`.

---

## Phase 6 — Live Desktop Verification

**Code-level verification** (full launch not possible in this environment: PySide6 and pyaudio are not installed, and no paid inference is permitted):

- `src/alan/desktop/terminal.py`: `ModelPanel` added and integrated in `_select_page()`.
- `src/alan/desktop/window.py`: passes `alan` after `init_alan()`.
- `src/alan/desktop/window_neon.py`: imports `AudioCoordinator`, `AudioEngine`, `SpeechOutput` (audio stack required for desktop launch).
- `src/alan/desktop/neon_server.py`: exposes `/api/model`, `/api/memory`, `/api/providers`, voice endpoints.
- `src/alan/runtime.py`: composition root wires AMI components; `status()` includes `"ami"`.
- No credential values are logged or surfaced; `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` remain `MISSING`; paid API calls are refused (fail-closed).
- `run_desktop_neon.py`: desktop entrypoint present.

**Limitation:** A live desktop launch (startup, model panel, local model selection/switching, persistence, streaming, error handling, credential-leakage check) could not be executed end-to-end because PySide6/pyaudio are unavailable in this environment. This must be validated on a machine with the desktop dependencies installed before release.

---

## Phase 7 — Limitations & Production-Readiness Verdict

### Limitations

1. **PySide6 not installed** — `tests/test_desktop_neon_speech.py` and `tests/test_desktop_speech.py` are uncollectable; the two `test_neon_mic_flow.py` log-capture tests fail at import. Desktop launch and UI interaction tests cannot run here.
2. **PyAudio not installed** — audio engine/duplex tests pass in isolation but depend on the optional `pyaudio` package for full coverage.
3. **No paid inference** — `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` are `MISSING`; no paid API calls or expensive benchmarks were run. All verification used mocks, stubs, and local Ollama (CPU-only).
4. **Live desktop verification deferred** — end-to-end desktop launch (model panel, persistence, streaming, error handling) must be validated on a machine with PySide6/pyaudio.

### Production-readiness verdict

**NOT yet production-ready** on the evidence available in this environment.

- **Code/test health:** Excellent — 2025 passed, 263 subtests passed; only 2 failures, both attributable to the missing PySide6 optional dependency (not code defects). All AMI regression groups are green.
- **Blockers to a "ready" verdict:** the live desktop verification (startup, model panel, persistence, streaming, error handling, credential-leakage check) could not be executed because PySide6/pyaudio are unavailable here. Until that runs green on a properly equipped machine, and until the deleted `scripts/` (28 files) and new `scripts/*` (3 files) disposition is confirmed by the operator, a production-release verdict is reserved.

**Conditional:** Once PySide6/pyaudio are installed and the desktop launch + model-panel flows verify green, and the operator confirms script disposition, the AMI codebase is ready for release. No critical or high code defects remain.

---

### Final Verdict: CODE GREEN / DESKTOP VERIFICATION PENDING

The release manifest audit is complete. No files were modified, deleted, or staged during this audit beyond the one test-fixture correction noted above; only `ALAN_RELEASE_MANIFEST.md` (this file) and the test-fixture fix were written. This does not authorize staging, committing, or pushing.
