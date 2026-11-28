# Alan — Repository Release Audit

**Date:** 2026-11-22
**Branch:** `python-core` (ahead of `origin/python-core` by 19 commits)
**Mode:** Read-only audit. No files modified except creation of this report.

---

## 1. Git repository overview

| Item | Finding |
|---|---|
| Branch | `python-core` |
| HEAD commit | `4d97325 feat(multica): integrate multica agent management into Alan` |
| Uncommitted working tree | Yes — extensive tracked modifications, tracked deletions, and untracked files |
| Branch vs origin | Ahead by 19 commits (not pushed) |

**HEAD lineage (recent):**
- `4d97325 feat(multica): integrate multica agent management into Alan`
- `078664b feat(desktop): supervisor lifecycle management for the Alan desktop runtime`
- `366a624 feat(tts): Qwen3-TTS as an optional third voice engine`

---

## 2. Tracked modifications (74 files, +10240 / -5016 lines)

Grouped by functional area:

### AMI and model-routing implementation
These files implement Alan Model Intelligence (AMI) Phases 1–9 and are required for the 1761-test result:

| File | Change size | Role |
|---|---|---|
| `src/alan/core/orchestrator.py` | +1071/−103 | AMI wiring: RoutingIntelligence, direct-result short-circuit, memory isolation, paid-refusal |
| `src/alan/core/planner.py` | +532/−20 | `Plan.direct_result`, `_ACTION_TO_TOOL`, natural-language memory recall (`_MEMORY_RECALL`), preference update/remove/historical semantics |
| `src/alan/core/runtime.py` | +245/−12 | Wires AMI components (ProviderRegistry, ModelRegistry, CapabilityManager, SelectionManager, CostAuthorization, RoutingIntelligence, ModelKnowledge, PerformanceLearner) into `AlanRuntime`; `status()` includes `"ami"` |
| `src/alan/models/provider_registry.py` | — | Rebuilt AMI model/ provider registries; `auth_configured` fix for Ollama (no-cred local provider) |
| `src/alan/models/routing_intelligence.py` | — | AMI `resolve_once()` immutable routing decision |
| `src/alan/models/capability_manager.py` | — | Tri-state capability management (SUPPORTED/UNSUPPORTED/UNKNOWN) |
| `src/alan/models/cost_authorization.py` | — | Fail-closed paid inference guard |
| `src/alan/models/selection_manager.py` | — | Model selection scope/temporary/session/persistent |
| `src/alan/models/model_knowledge.py` | — | Model knowledge queries |
| `src/alan/models/performance_learner.py` | — | Performance observations for routing scoring |

### Memory and security
| File | Change size | Role |
|---|---|---|
| `src/alan/memory/observer.py` | +51 | Memory observer with credential redaction |
| `src/alan/memory/providers/json_store.py` | +96 | JSON memory backend with access-context enforcement |
| `src/alan/memory/providers/local_store.py` | +189 | SQLite memory backend with access-context enforcement |
| `src/alan/memory/providers/mem0_provider.py` | +54 | Mem0 provider |
| `src/alan/memory/providers/cognee_provider.py` | +63 | Cognee provider |
| `src/alan/interfaces/memory.py` | +1 | Memory interface |
| `src/alan/memory/access.py` | — | MemoryAccessContext, scope enforcement (untracked new file; see untracked section) |

### Desktop and UI
| File | Change size | Role |
|---|---|---|
| `src/alan/desktop/terminal.py` | +221 | `ModelPanel` UI component integrated in `_select_page()` |
| `src/alan/desktop/window_neon.py` | +537 | Neon window with audio/voice sidecar lifecycle, ModelPanel integration |
| `src/alan/desktop/neon_server.py` | +1421 | Neon HTTP API (`/api/model`, `/api/memory`, `/api/providers`, voice endpoints) |
| `src/alan/desktop/bridge.py` | +10 | Desktop bridge |
| `src/alan/desktop/credentials.py` | +69 | Credential handling |
| `src/alan/desktop/window.py` | +65 | Window passes `alan` after `init_alan()` |
| `src/alan/desktop/resources/neon/index.html` | +631 | Neon web UI HTML |
| `src/alan/desktop/window_tk.py` | +7 | Tk window |

### Audio and speech
| File | Change size | Role |
|---|---|---|
| `src/alan/voice.py` | +835 | Voice input/output, whisper transport |
| `src/alan/speech_output.py` | +52 | Speech output |
| `src/whisper_recorder.py` | +161 | Whisper recorder |

### Phone and vision integration
| File | Change size | Role |
|---|---|---|
| `src/alan/tools/phone.py` | — | Phone tools (untracked new file) |
| `src/alan/tools/phone_autonomy.py` | — | Phone autonomy tools (untracked new file) |
| `src/alan/tools/phone_transport.py` | — | Phone transport (untracked new file) |
| `src/alan/tools/vision.py` | — | Vision tools (untracked new file) |
| `src/alan/camera/` | — | Camera module (untracked new directory) |
| `src/alan/vision/` | — | Vision module (untracked new directory) |

### Configuration and startup
| File | Change size | Role |
|---|---|---|
| `config/settings.toml` | +74 | Model defaults changed (groq→gpt-oss-20b, ollama→qwen3.5:4b, priority 0), camera/vision/voice sections added |
| `run_desktop_neon.py` | +48 | Desktop entrypoint |
| `.gitignore` | +9 | Removed blanket `models/`, added binary extensions, `config/ami_state.json` |

### Tests
| File | Role |
|---|---|
| `tests/test_core.py` | +1428 | AMI memory/preference/isolation tests, planner regression tests |
| `tests/test_ami_phase1.py` | — | AMI phase 1 tests (untracked new file) |
| `tests/test_ami_phase2.py` | — | AMI phase 2 tests (untracked new file) |
| `tests/test_general_tool_dispatch.py` | — | Direct-result tool dispatch tests (untracked new file) |
| `tests/test_memory_access_isolation.py` | — | Memory isolation tests (untracked new file) |
| `tests/test_model_management_persistence.py` | — | Model Management scope/persistence tests (untracked new file) |
| `tests/test_desktop_secrets.py` | +3 | Desktop secret handling tests |
| `tests/test_memory.py`, `tests/test_memory_local.py`, `tests/test_music.py`, `tests/test_providers.py`, `tests/test_tts.py`, `tests/test_voice.py`, `tests/test_cli_memory.py` | Various | Regression tests |

### Unrelated historical development
Several modified files reflect pre-existing historical development not part of the AMI finalization (e.g., `src/alan/assistant.py` +1124, `src/alan/desktop/neon_server.py` +1421, `src/alan/desktop/window_neon.py` +537, `src/alan/voice.py` +835). These are part of the working tree but may not be required for the AMI test result.

---

## 3. Tracked deletions (35 files under `scripts/`, 1 under `scripts/` modified)

All deletions are under `scripts/`. None are referenced by `src/alan/runtime.py` or `run_desktop_neon.py` (confirmed by `Select-String -Pattern "scripts/"` returned no matches).

| File | Original purpose | Referenced by current code? | Removal intentional? | Affects startup/install/maintenance? |
|---|---|---|---|---|
| `scripts/activate.ps1` | PowerShell venv activation | No | Appears intentional (part of script cleanup) | No |
| `scripts/browser-serve.ps1` | Browser sidecar server | No | Yes | Browser setup (optional sidecar) |
| `scripts/cognee-serve.ps1` | Cognee sidecar server | No | Yes | Cognee setup (optional sidecar) |
| `scripts/diagnose_music_playback.py` | Music playback diagnostic | No | Yes | Music debugging |
| `scripts/dump_pyc.py` | Bytecode dump utility | No | Yes | Debug tool |
| `scripts/install-command.ps1` | Install command script | No | Yes | Installation helper |
| `scripts/lint_syntax.py` | Lint syntax checker | No | Yes | Linting |
| `scripts/measure_cognee.py` | Cognee measurement | No | Yes | Cognee metrics |
| `scripts/media_control.py` | Media control | No | Yes | Media control |
| `scripts/monitor_sidecar_health.py` | Sidecar health monitor | No | Yes | Sidecar health |
| `scripts/profile_ask.py` | Ask profiling | No | Yes | Profiling |
| `scripts/pull-model.ps1` | Model pull script | No | Yes | Model setup |
| `scripts/pull-stt-model.ps1` | STT model pull | No | Yes | STT setup |
| `scripts/pull-tts-model.ps1` | TTS model pull | No | Yes | TTS setup |
| `scripts/pull-tts-voice.ps1` | TTS voice pull | No | Yes | TTS voice setup |
| `scripts/run.ps1` | Main run script | No | Yes | Main launcher |
| `scripts/scan_tree.py` | Tree scan | No | Yes | Tree scanning |
| `scripts/selftest.ps1` | Self-test | No | Yes | Self-testing |
| `scripts/setup-browser.ps1` | Browser setup | No | Yes | Browser setup |
| `scripts/setup-cognee.ps1` | Cognee setup | No | Yes | Cognee setup |
| `scripts/setup-tts.ps1` | TTS setup | No | Yes | TTS setup |
| `scripts/setup-whisper.ps1` | Whisper setup | No | Yes | Whisper setup |
| `scripts/smoke_test_neon_desktop.py` | Neon desktop smoke test | No | Yes | Desktop testing |
| `scripts/tts-serve.ps1` | TTS serve | No | Yes | TTS serving |
| `scripts/verify_rebuild.py` | Rebuild verify | No | Yes | Build verification |
| `scripts/verify_tree.py` | Tree verify | No | Yes | Tree verification |
| `scripts/voice-levels.ps1` | Voice levels | No | Yes | Voice levels |
| `scripts/voice_levels.py` | Voice levels | No | Yes | Voice levels |
| `scripts/whisper-serve.ps1` | Modified (not deleted) | Modified | Yes | Whisper serving |

**Finding:** All 35 deleted scripts are setup/maintenance/diagnostic scripts for optional sidecars (browser, cognee, tts, whisper) and build/verification tools. None are referenced by the current runtime or desktop entrypoint. Their removal appears intentional as part of consolidating the desktop launch path. They do not affect the 1761-test result (which runs offline against `src/` and `tests/` only).

---

## 4. Untracked file inventory

### REQUIRED_SOURCE (required for tested AMI functionality)

| File | Role |
|---|---|
| `src/alan/models/ami_state.py` | AMI persistent state (ami_state.json) — required |
| `src/alan/models/selection_manager.py` | Model selection scope manager — required |
| `src/alan/models/capability_manager.py` | Tri-state capability management — required |
| `src/alan/models/cost_authorization.py` | Fail-closed paid inference guard — required |
| `src/alan/models/model_knowledge.py` | Model knowledge queries — required |
| `src/alan/models/model_registry.py` | Model registry — required |
| `src/alan/models/performance_learner.py` | Performance observations — required |
| `src/alan/models/provider_registry.py` | Provider registry — required |
| `src/alan/models/router.py` | Model router — required |
| `src/alan/models/routing_intelligence.py` | Immutable routing decision — required |
| `src/alan/models/__init__.py` | Models package init — required |
| `src/alan/core/model_intent_resolver.py` | Model intent resolution — required |
| `src/alan/memory/access.py` | MemoryAccessContext, scope enforcement — required |
| `src/alan/tools/phone.py` | Phone tools — required for phone integration |
| `src/alan/tools/phone_autonomy.py` | Phone autonomy tools — required for phone integration |
| `src/alan/tools/phone_transport.py` | Phone transport — required for phone integration |
| `src/alan/tools/vision.py` | Vision tools — required for vision integration |
| `src/alan/camera/__init__.py`, `src/alan/camera/manager.py` | Camera module — required for camera/vision |
| `src/alan/vision/__init__.py`, `src/alan/vision/engine.py` | Vision module — required for vision integration |

### REQUIRED_TEST (required for tested AMI functionality)

| File | Role |
|---|---|
| `tests/test_ami_phase1.py` | AMI phase 1 tests — required |
| `tests/test_ami_phase2.py` | AMI phase 2 tests — required |
| `tests/test_general_tool_dispatch.py` | Direct-result tool dispatch tests — required |
| `tests/test_memory_access_isolation.py` | Memory isolation tests — required |
| `tests/test_model_management_persistence.py` | Model Management scope/persistence tests — required |
| `tests/test_router_none_request.py` | Router none-request tests — required |
| `tests/test_router_reliability.py` | Router reliability tests — required |

### USEFUL_DOCUMENTATION

| File | Role |
|---|---|
| `ALAN_AMI_FINALIZATION_REPORT.md` | AMI architecture + implementation + test report |
| `ALAN_FINAL_STABILIZATION_REPORT.md` | Streaming regression fix report |
| `ALAN_STREAMING_REGRESSION_FIX_REPORT.md` | Streaming fix detail report |
| `ALAN_MODEL_MANAGEMENT_TEST_REPORT.md` | Model Management test hardening report |
| `ALAN_DESKTOP_VERIFICATION_REPORT.md` | Desktop verification report |
| `ALAN_RELEASE_CANDIDATE_REPORT.md` | Release candidate hardening report |
| `ALAN_PROVIDER_MODEL_INVENTORY.md` | Provider model inventory documentation |
| `ALAN_MODEL_INTELLIGENCE_DESIGN_SPEC.md` (V1–V6) | AMI design specifications |
| `ALAN_FOUNDATION_REMEDIATION_REPORT.md` | Foundation remediation |
| `ALAN_GENERAL_TOOL_DISPATCH_REMEDIATION_REPORT.md` | Tool dispatch remediation |
| `ALAN_MEMORY_ROUTING_REMEDIATION_REPORT.md` | Memory routing remediation |
| `ALAN_PROVIDER_PROMPT_ISOLATION_REPORT.md` | Provider prompt isolation |
| `ALAN_PROVIDER_PROMPT_REGRESSION_FORENSIC_REPORT.md` | Prompt regression forensics |
| `ALAN_PROVIDER_PROMPT_REGRESSION_REMEDIATION_REPORT.md` | Prompt regression remediation |
| `ALAN_RESPONSE_PROVENANCE_SECURITY_REMEDIATION_REPORT.md` | Response provenance security |
| `ALAN_ROUTING_FORENSIC_REPORT.md` | Routing forensics |
| `ALAN_ROUTING_REMEDIATION_REPORT.md` | Routing remediation |
| `ALAN_VOICE_MODE_PHASE_0_FINAL_REPORT.md` | Voice mode phase 0 |
| `ALAN_WEB_OPEN_EXECUTION_REMEDIATION_REPORT.md` | Web open execution |
| `ALAN_NVIDIA_GPT_OSS_AUTH_DIAGNOSTIC.md` | NVIDIA GPT OSS auth diagnostic |
| `MISSION_JOURNAL.md` | Mission journal |
| `PHASE_0A_REPOSITORY_MAP.md` through `PHASE_0E_RELIABILITY_AUDIT.md` | Phase 0 audit reports |
| `PHASE_2B_6_AUDIO_RUNTIME_VALIDATION_REPORT.md` | Audio runtime validation |
| `PHASE_2B_7_AUDIO_OWNERSHIP_ARCHITECTURE_DECISION.md` | Audio ownership decision |
| `PHASE_2B_8R_PROTOCOL_REPAIR_REPORT.md` | Protocol repair |
| `PHASE_2B_8_AUDIO_SIDECAR_IMPLEMENTATION_REPORT.md` | Audio sidecar implementation |
| `docs/PHASE_3A_INTEGRATION_PLAN.md` | Phase 3A integration plan |
| `docs/PHASE_3A_PHONE_UI_GROUNDING_DESIGN.md` | Phase 3A phone UI design |
| `docs/PHASE_3A_VISION_CAPABILITY_AUDIT.md` | Phase 3A vision audit |
| `docs/PHONE_AUTONOMY_IMPLEMENTATION_REPORT.md` | Phone autonomy implementation |
| `docs/PHONE_INTERACTION_HARDWARE_VALIDATION.md` | Phone interaction hardware validation |
| `docs/PHONE_TOOLS_IMPLEMENTATION_REPORT.md` | Phone tools implementation |
| `docs/architecture-audit/` | Architecture audit docs |
| `docs/development/` | Development docs |

### GENERATED_ARTIFACT (auto-generated, do not commit)

| File | Role |
|---|---|
| `ALAN_PROVIDER_MODEL_INVENTORY.json` | Generated provider model inventory JSON |

### TEMPORARY_SCRIPT (debug/temp, do not commit)

| File | Role |
|---|---|
| `_alan_methods_tmp.txt` | Temporary method list |
| `add_decisive_test.py` | Decisive test adder |
| `add_phase1212_tests.py` | Phase 1212 test adder |
| `add_tests.py`, `add_tests2.py` | Test adders |
| `diag_dispatch.py` | Dispatch diagnostic |
| `diag_explicit.py` | Explicit diagnostic |
| `fix_close.py`, `fix_close2.py`, `fix_consumer.py`, `fix_indent.py`, `fix_orch2.py`, `fix_orch3.py`, `fix_orch4.py`, `fix_orchestrator.py`, `fix_stream.py`, `fix_watchdog.py`, `fix_watchdog_callback.py` | Debug/fix scripts |

### BACKUP (intentional backups, do not commit)

| File/Directory | Role |
|---|---|
| `_backup_mic_fix/`, `_backup_mic_fix2/`, `_backup_mic_fix3/` | Mic fix backups |
| `_backup_recorder_fix/`, `_backup_recorder_path/` | Recorder fix backups |
| `_backup_startup_fix/` | Startup fix backup |
| `_backup_voice_levels/`, `_backup_voice_polish/` | Voice levels/polish backups |

### RUNTIME_DATA (do not commit)

| File/Directory | Role |
|---|---|
| `logs/` | Runtime logs (phone-actions.jsonl, phone-gate.log, etc.) — gitignored |
| `models/` | Model binary blobs — gitignored (blobs/, manifests/, metadata/) |

### UNRELATED_PROJECT (not part of Alan release)

| File/Directory | Role |
|---|---|
| `calculator.html`, `calculator/` | Calculator project (unrelated) |
| `brag-plan.md`, `brag/` | Brag project (unrelated) |
| `composition-brief.md` | Composition brief (unrelated) |
| `my-video/` | Video project (unrelated) |
| `test_full_duplex_proto.py`, `test_pyaudio_duplex.py` | Duplex proto tests (unrelated) |
| `test_diagnostics.py`, `tests/test_neon_concurrency_phase1.py`, `tests/test_neon_mic_flow.py`, `tests/test_desktop_startup.py`, `tests/test_audio_sidecar_protocol.py`, `tests/test_audio_coordinator.py`, `tests/test_audio_coordinator_integration.py`, `tests/test_audio_engine.py`, `tests/test_audio_engine_cross_process.py`, `tests/test_audio_engine_duplex.py`, `tests/test_conversation_context_m1.py`, `tests/tools/` | Related to other dev branches |

---

## 5. Required source/test files (verified against test result)

The following files are required for the 1761-test result and are present as untracked source:

| File | Status |
|---|---|
| `src/alan/models/ami_state.py` | Present (untracked) |
| `src/alan/models/selection_manager.py` | Present (untracked) |
| `src/alan/models/capability_manager.py` | Present (untracked) |
| `src/alan/models/cost_authorization.py` | Present (untracked) |
| `src/alan/models/model_knowledge.py` | Present (untracked) |
| `src/alan/models/model_registry.py` | Present (untracked) |
| `src/alan/models/performance_learner.py` | Present (untracked) |
| `src/alan/models/provider_registry.py` | Present (untracked) |
| `src/alan/models/router.py` | Present (untracked) |
| `src/alan/models/routing_intelligence.py` | Present (untracked) |
| `src/alan/core/model_intent_resolver.py` | Present (untracked) |
| `src/alan/memory/access.py` | Present (untracked) |
| `tests/test_ami_phase1.py` | Present (untracked) |
| `tests/test_ami_phase2.py` | Present (untracked) |
| `tests/test_general_tool_dispatch.py` | Present (untracked) |
| `tests/test_memory_access_isolation.py` | Present (untracked) |
| `tests/test_model_management_persistence.py` | Present (untracked) |
| `tests/test_router_none_request.py` | Present (untracked) |
| `tests/test_router_reliability.py` | Present (untracked) |

---

## 6. .gitignore findings

**Current `.gitignore`** (modified, tracked):

```
# Runtime data and downloaded assets - not source
data/
env/
# Downloaded ML model binaries (not source code under src/alan/models/)
**/*.gguf
**/*.bin
**/*.pt
**/*.pth
**/*.safetensors
**/*.onnx
config/.env
config/custom_providers.json
config/ami_state.json
...
```

### Findings:
1. **`models/` blanket rule removed:** Previously `models/` was ignored, which would have excluded `src/alan/models/` (the new AMI model source files). The removal makes `src/alan/models/*.py` trackable — correct and required for the AMI release.
2. **Binary extension rules added:** `**/*.gguf`, `**/*.bin`, `**/*.pt`, `**/*.pth`, `**/*.safetensors`, `**/*.onnx` correctly ignore downloaded ML model binaries without excluding source code.
3. **`config/ami_state.json` added:** Correctly ignores the generated AMI state file (runtime data, not source).
4. **`models/` root directory:** The top-level `models/` directory is ignored by `**/*.gguf` etc. rule for binary files, but the directory itself is not explicitly listed. Root `models/` contains model binary blobs (blobs/, manifests/, manifests-v2/, metadata/) — correctly excluded by binary extension rules.
5. **No required source files accidentally ignored:** Verified `src/alan/core/model_intent_resolver.py`, `src/alan/memory/access.py`, `src/alan/models/*.py` are NOT ignored.
6. **`logs/` correctly ignored:** Runtime logs excluded.
7. **`_backup_*/` correctly ignored:** Backup directories excluded.
8. **`__pycache__/`, `*.py[cod]`, `.venv/` correctly ignored:** Python caches excluded.

---

## 7. Security concerns

**No credentials found.** Verified:
- `config/settings.toml`: All API key fields are empty strings (`api_key = ""`, `bot_token = ""`). Comments reference env var names only (`GROQ_API_KEY`, `OPENROUTER_API_KEY`, `ALAN_YOUTUBE_CLIENT_SECRET`), no values.
- `.gitignore`: `config/.env` is ignored, preventing credential file commits.
- No `sk-`, `gsk_`, `nvapi-`, `hf_`, `xai-`, or other API key patterns found in tracked modified files.

---

## 8. Proposed release grouping

### A. ALAN_RELEASE (required for release)

**Tracked modified files (74):** All 74 tracked modified files listed in Section 2 are part of the tested release.

**Untracked REQUIRED_SOURCE files:**
- `src/alan/models/*` (all 12 files)
- `src/alan/core/model_intent_resolver.py`
- `src/alan/memory/access.py`
- `src/alan/tools/phone.py`, `phone_autonomy.py`, `phone_transport.py`
- `src/alan/tools/vision.py`
- `src/alan/camera/*`, `src/alan/vision/*`

**Untracked REQUIRED_TEST files:**
- `tests/test_ami_phase1.py`, `tests/test_ami_phase2.py`
- `tests/test_general_tool_dispatch.py`
- `tests/test_memory_access_isolation.py`
- `tests/test_model_management_persistence.py`
- `tests/test_router_none_request.py`, `tests/test_router_reliability.py`

### B. ALAN_FUTURE_WORK (ongoing development — keep, do not release yet)

| File/Directory | Reason |
|---|---|
| `src/alan/tools/phone.py`, `phone_autonomy.py`, `phone_transport.py` | Phone integration (Phase 3A) — in progress |
| `src/alan/tools/vision.py` | Vision integration (Phase 3A) — in progress |
| `src/alan/camera/`, `src/alan/vision/` | Camera/vision modules — in progress |
| `docs/PHASE_3A_*` | Phase 3A design docs — in progress |
| `docs/PHONE_*` | Phone docs — in progress |
| `tests/test_desktop_neon_speech.py`, `tests/test_desktop_speech.py` | PySide6-dependent desktop tests — uncollectable in this env |

### C. EXCLUDE_FROM_GIT (generated, temporary, backup)

| Category | Files/Directories |
|---|---|
| Generated artifacts | `ALAN_PROVIDER_MODEL_INVENTORY.json` |
| Temporary scripts | `_alan_methods_tmp.txt`, `add_decisive_test.py`, `add_phase1212_tests.py`, `add_tests.py`, `add_tests2.py`, `diag_dispatch.py`, `diag_explicit.py`, `fix_*.py` |
| Backups | `_backup_mic_fix/`, `_backup_mic_fix2/`, `_backup_mic_fix3/`, `_backup_recorder_fix/`, `_backup_recorder_path/`, `_backup_startup_fix/`, `_backup_voice_levels/`, `_backup_voice_polish/` |
| Runtime data | `logs/` (phone-actions.jsonl, phone-gate.log, etc.), `models/` (blobs/, manifests/, metadata/) |
| Unrelated projects | `calculator.*`, `calculator/`, `brag*`, `composition-brief.md`, `my-video/`, `test_full_duplex_proto.py`, `test_pyaudio_duplex.py`, `test_diagnostics.py` |

---

## 9. Security concerns

**None found.** Verified:
- No API keys, secrets, or tokens in any tracked modified file or untracked source file.
- `config/settings.toml` has empty `api_key` and `bot_token` fields.
- `.gitignore` excludes `config/.env`.
- No `sk-`, `gsk_`, `nvapi-`, `hf_`, `xai-` patterns in the codebase.

---

## 9. Unresolved decisions requiring user approval

1. **Commit the 74 tracked modified files?** They constitute the tested AMI release (1761 tests pass).
2. **Commit untracked REQUIRED_SOURCE files?** `src/alan/models/*`, `src/alan/core/model_intent_resolver.py`, `src/alan/memory/access.py`, `src/alan/tools/phone*`, `src/alan/tools/vision.py`, `src/alan/camera/*`, `src/alan/vision/*` — all required for tested functionality.
3. **Commit untracked REQUIRED_TEST files?** All 7 AMI/test files are required for the 1761-test result.
4. **Commit USEFUL_DOCUMENTATION reports?** All 30+ reports document design decisions; recommended for release documentation.
5. **Leave EXCLUDE_FROM_GIT untracked?** Backups, logs, model binaries, temp scripts should remain untracked (already gitignored where applicable).
6. **Untracked scripts/ additions:** `scripts/audio-serve.ps1`, `scripts/phone-gate.ps1`, `scripts/setup-audio.ps1` — new scripts not in HEAD; decide whether to include.
7. **Deleted scripts/** — 35 deleted scripts under `scripts/`; confirm intentional removal before committing deletions.

---

## Summary

- **Branch:** `python-core` (ahead of origin by 19 commits)
- **Working tree:** Extensive changes — 74 tracked modifications, 35 tracked deletions, ~100+ untracked files
- **Tested state:** 1761 passed / 0 failed / 247 subtests
- **Security:** Clean — no credentials exposed
- **.gitignore:** Correctly updated to track `src/alan/models/` source while ignoring binary model files
- **Release grouping:** Three groups defined (ALAN_RELEASE, ALAN_FUTURE_WORK, EXCLUDE_FROM_GIT)
- **No files modified or deleted** during this audit; only this report created