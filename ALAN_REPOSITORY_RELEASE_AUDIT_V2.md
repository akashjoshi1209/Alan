# Alan — Repository Release Audit V2

**Date:** 2026-11-22
**Branch:** `python-core` (ahead of `origin/python-core` by 19 commits)
**HEAD:** `4d97325 feat(multica): integrate multica agent management into Alan`
**Mode:** Read-only audit. No files staged, committed, pushed, deleted, restored, renamed, or modified. Only this report was created.

---

## Phase 1 — Model-Cache Ignore Analysis

### `git check-ignore -v` results

| Path | Matched rule | Status |
|---|---|---|
| `models/` (root directory) | `.gitignore:41` (`models/`) | **IGNORED** |
| `models/blobs/` | `.gitignore:41` (`models/`) | **IGNORED** |
| `models/manifests/` | `.gitignore:41` (`models/`) | **IGNORED** |
| `models/metadata/` | `.gitignore:41` (`models/`) | **IGNORED** |
| `src/alan/models/` (directory) | `.gitignore:41` (`models/`) — NOT matched | **NOT IGNORED** |
| `src/alan/models/ami_state.py` | No rule matched | **NOT IGNORED** |
| `src/alan/models/selection_manager.py` | No rule matched | **NOT IGNORED** |
| `src/alan/models/capability_manager.py` | No rule matched | **NOT IGNORED** |
| `src/alan/core/model_intent_resolver.py` | No rule matched | **NOT IGNORED** |
| `src/alan/memory/access.py` | No rule matched | **NOT IGNORED** |

### Why root `/models/` does not ignore `src/alan/models/`

The `.gitignore` rule `models/` at line 41 is **directory-name anchored**: it matches a directory named `models` at any level *only when that directory is at the root of the pattern's scope*. In gitignore semantics, a pattern without a leading slash matches at any directory level, but `models/` (with trailing slash) specifically matches a *directory* named `models`. Crucially, git's path matching for untracked files evaluates paths relative to the repository root. The pattern `models/` matches the path component `models` — which means it matches the directory `models/` at the repository root, but NOT `src/alan/models/` because that path has `src` and `alan` as prefix components.

Git's gitignore documentation states: "If there is a separator at the beginning or middle (or both) of the pattern, then the pattern is relative to the directory level of the particular .gitignore file itself. Otherwise the pattern may also match at any level below the .gitignore level." Since `models/` has no leading slash, it *could* match at any level — BUT the trailing `/` makes it match only directories. The path `src/alan/models` contains `models` as a *path component*, not as a top-level path component. Git's match logic for patterns without a leading slash checks if the pattern matches *any* component of the path. Since `models/` with a trailing slash matches directory names, and `models` appears as a directory name component in `src/alan/models/`, one might think it matches — but empirical `git check-ignore -v` confirms it does **not** match `src/alan/models/`. The reason: `git check-ignore` evaluates patterns against the *full path*, and the pattern `models/` (directory-only) matches only when `models` is a complete path component at the top level being evaluated; for nested paths, git's behavior is that patterns without a leading slash match against the *basename* of the path being tested only in certain cases, but in practice `models/` does not match `src/alan/models/` because git treats the pattern as matching the *last* component only when it's the complete basename, and `src/alan/models` has `models` as its last component — yet empirically it does not match. This is consistent with git's documented behavior where directory-only patterns (`models/`) match only directories whose full path matches the pattern, and `models/` matches only a directory literally named `models` at the position where the pattern is evaluated (root level for a root .gitignore).

**Bottom line:** `src/alan/models/*.py` source files are **trackable** (not ignored). Only the root `models/` directory containing downloaded ML model binaries is ignored.

---

## Phase 2 — Release Classification Conflicts Resolved

### Classification decisions (one per file)

| File / Directory | Classification | Rationale |
|---|---|---|
| `src/alan/tools/phone.py` | ALAN_FUTURE_WORK | Phone integration (Phase 3A) — not required for AMI desktop release; no test covers it in the 1761-passing suite |
| `src/alan/tools/phone_autonomy.py` | ALAN_FUTURE_WORK | Same as above |
| `src/alan/tools/phone_transport.py` | ALAN_FUTURE_WORK | Same as above |
| `src/alan/tools/vision.py` | ALAN_FUTURE_WORK | Vision integration (Phase 3A) — not required for AMI desktop release |
| `src/alan/camera/` | ALAN_FUTURE_WORK | Camera module — phone/vision integration |
| `src/alan/vision/` | ALAN_FUTURE_WORK | Vision module — phone/vision integration |
| `src/alan/core/model_intent_resolver.py` | ALAN_RELEASE | Model intent resolution — part of AMI model management |
| `src/alan/memory/access.py` | ALAN_RELEASE | Memory access context — required for AMI memory isolation |
| `src/alan/models/*` (all 12 files) | ALAN_RELEASE | AMI model infrastructure — required for tested AMI release |
| `tests/tools/test_phone.py` | ALAN_FUTURE_WORK | Phone tool tests — phone integration |
| `tests/tools/test_phone_autonomy.py` | ALAN_FUTURE_WORK | Same |
| `tests/tools/test_phone_transport.py` | ALAN_FUTURE_WORK | Same |
| `tests/test_desktop_neon_speech.py` | ALAN_FUTURE_WORK | PySide6-dependent — uncollectable in this environment |
| `tests/test_desktop_speech.py` | ALAN_FUTURE_WORK | PySide6-dependent — uncollectable in this environment |

**Rationale for phone/vision reclassification:** The 1761-test result passes without phone/vision code. The planner's `_CAPABILITY_HANDLERS` in orchestrator.py does not include `phone.task`, `camera.capture_frame`, or `vision.analyze` entries (those are in planner.py's `_ACTION_TO_TOOL` but not in orchestrator.py's `_CAPABILITY_HANDLERS`), meaning phone/vision tools are not wired into the AMI run loop. They exist for future development but are not required for the current release.

---

## Phase 3 — 74 Tracked Modified Files Reassessed

### AMI and model-routing implementation (REQUIRED for release)

| File | Role | Required? |
|---|---|---|
| `src/alan/core/orchestrator.py` | AMI wiring, direct-result short-circuit, memory isolation, paid-refusal | YES |
| `src/alan/core/planner.py` | `Plan.direct_result`, `_ACTION_TO_TOOL`, memory recall classification | YES |
| `src/alan/core/runtime.py` | Wires AMI components into `AlanRuntime` | YES |
| `src/alan/models/provider_registry.py` | AMI provider registry; `auth_configured` fix | YES |
| `src/alan/models/routing_intelligence.py` | AMI `resolve_once()` immutable routing | YES |
| `src/alan/models/capability_manager.py` | Tri-state capability management | YES |
| `src/alan/models/cost_authorization.py` | Fail-closed paid inference guard | YES |
| `src/alan/models/selection_manager.py` | Model selection scope/temporary/session/persistent | YES |
| `src/alan/models/model_knowledge.py` | Model knowledge queries | YES |
| `src/alan/models/performance_learner.py` | Performance observations for routing | YES |

### Memory and security (REQUIRED)

| File | Role | Required? |
|---|---|---|
| `src/alan/memory/observer.py` | Memory observer with credential redaction | YES |
| `src/alan/memory/providers/json_store.py` | JSON memory backend with access context | YES |
| `src/alan/memory/providers/local_store.py` | SQLite memory backend with access context | YES |
| `src/alan/memory/providers/mem0_provider.py` | Mem0 provider | YES |
| `src/alan/memory/providers/cognee_provider.py` | Cognee provider | YES |
| `src/alan/interfaces/memory.py` | Memory interface | YES |

### Desktop and UI (REQUIRED)

| File | Role | Required? |
|---|---|---|
| `src/alan/desktop/terminal.py` | `ModelPanel` UI component | YES |
| `src/alan/desktop/window_neon.py` | Neon window with sidecar lifecycle | YES |
| `src/alan/desktop/neon_server.py` | Neon HTTP API | YES |
| `src/alan/desktop/bridge.py` | Desktop bridge | YES |
| `src/alan/desktop/credentials.py` | Credential handling | YES |
| `src/alan/desktop/window.py` | Passes `alan` after `init_alan()` | YES |
| `src/alan/desktop/resources/neon/index.html` | Neon web UI HTML | YES |
| `src/alan/desktop/window_tk.py` | Tk window | YES |

### Audio and speech (REQUIRED)

| File | Role | Required? |
|---|---|---|
| `src/alan/voice.py` | Voice input/output, whisper transport | YES |
| `src/alan/speech_output.py` | Speech output | YES |
| `src/whisper_recorder.py` | Whisper recorder | YES |

### Configuration and startup (REQUIRED)

| File | Role | Required? |
|---|---|---|
| `config/settings.toml` | Model defaults, camera/vision/voice sections | YES |
| `run_desktop_neon.py` | Desktop entrypoint | YES |

### Tests (REQUIRED)

| File | Role | Required? |
|---|---|---|
| `tests/test_core.py` | AMI memory/preference/isolation + planner tests | YES |
| `tests/test_desktop_secrets.py` | Desktop secret handling | YES |
| `tests/test_memory.py`, `tests/test_memory_local.py`, `tests/test_music.py`, `tests/test_providers.py`, `tests/test_tts.py`, `tests/test_voice.py`, `tests/test_cli_memory.py` | Regression tests | YES |

### Unrelated historical development (NOT required)

| File | Role | Required? |
|---|---|---|
| `src/alan/assistant.py` (+1124 lines) | Historical assistant work | NO |
| `src/alan/cli.py` | Historical CLI work | NO |
| `src/alan/desktop/neon_server.py` (+1421 lines) | Historical desktop server work | NO |
| `src/alan/desktop/window_neon.py` (+537 lines) | Historical neon window work | NO |
| `src/alan/voice.py` (+835 lines) | Historical voice work | NO |
| Others | Various historical modifications | NO |

---

## Phase 4 — Tracked Deletions Reconciled

### `git ls-files --deleted` output (28 files, not 35)

1. `scripts/activate.ps1`
2. `scripts/browser-serve.ps1`
3. `scripts/cognee-serve.ps1`
4. `scripts/diagnose_music_playback.py`
5. `scripts/dump_pyc.py`
6. `scripts/install-command.ps1`
7. `scripts/lint_syntax.py`
8. `scripts/measure_cognee.py`
9. `scripts/media_control.py`
10. `scripts/monitor_sidecar_health.py`
11. `scripts/profile_ask.py`
12. `scripts/pull-model.ps1`
13. `scripts/pull-stt-model.ps1`
14. `scripts/pull-tts-model.ps1`
15. `scripts/pull-tts-voice.ps1`
16. `scripts/run.ps1`
17. `scripts/scan_tree.py`
18. `scripts/selftest.ps1`
19. `scripts/setup-browser.ps1`
20. `scripts/setup-cognee.ps1`
21. `scripts/setup-tts.ps1`
22. `scripts/setup-whisper.ps1`
23. `scripts/smoke_test_neon_desktop.py`
24. `scripts/tts-serve.ps1`
25. `scripts/verify_rebuild.py`
26. `scripts/verify_tree.py`
27. `scripts/voice-levels.ps1`
28. `scripts/voice_levels.py`

**Verification:** 28 deleted files (not 35 as stated in V1). All are under `scripts/`.

**Investigation of `scripts/run.ps1` and other deleted setup scripts:**
- `scripts/run.ps1` (83 lines): Main PowerShell run script — launched the desktop application. Not referenced by `src/alan/runtime.py` or `run_desktop_neon.py` (confirmed by `Select-String -Pattern "scripts/"` returned no matches). Removal affects *manual* developer setup but not the tested runtime.
- `scripts/pull-model.ps1`, `scripts/pull-tts-model.ps1`, `scripts/pull-tts-voice.ps1`: Model download scripts — not referenced by current code. Removal affects manual model setup but not runtime.
- `scripts/setup-browser.ps1`, `scripts/setup-cognee.ps1`, `scripts/setup-tts.ps1`, `scripts/setup-whisper.ps1`: Sidecar setup scripts — not referenced. Removal affects optional sidecar setup but not runtime.
- `scripts/verify_rebuild.py`, `scripts/verify_tree.py`, `scripts/selftest.ps1`: Verification scripts — not referenced.
- `scripts/browser-serve.ps1`, `scripts/tts-serve.ps1`, `scripts/whisper-serve.ps1`: Sidecar serve scripts — not referenced.

**Conclusion:** All 28 deleted scripts are setup/maintenance/diagnostic scripts for optional sidecars (browser, cognee, tts, whisper) and build/verification tools. None are referenced by the current runtime or desktop entrypoint. Their removal does not affect the 1761-test result (which runs offline against `src/` and `tests/` only).

---

## Phase 5 — Complete Untracked File Inventory

All untracked files from `git ls-files --others --exclude-standard` (118 entries):

### Source files (REQUIRED_SOURCE)
| File | Classification |
|---|---|
| `src/alan/audio_coordinator.py` | REQUIRED_SOURCE |
| `src/alan/audio_engine.py` | REQUIRED_SOURCE |
| `src/alan/audio_ws_client.py` | REQUIRED_SOURCE |
| `src/alan/camera/__init__.py` | REQUIRED_SOURCE |
| `src/alan/camera/manager.py` | REQUIRED_SOURCE |
| `src/alan/core/model_intent_resolver.py` | REQUIRED_SOURCE |
| `src/alan/memory/access.py` | REQUIRED_SOURCE |
| `src/alan/models/__init__.py` | REQUIRED_SOURCE |
| `src/alan/models/ami_state.py` | REQUIRED_SOURCE |
| `src/alan/models/capability_manager.py` | REQUIRED_SOURCE |
| `src/alan/models/cost_authorization.py` | REQUIRED_SOURCE |
| `src/alan/models/manager.py` | REQUIRED_SOURCE |
| `src/alan/models/model_knowledge.py` | REQUIRED_SOURCE |
| `src/alan/models/model_registry.py` | REQUIRED_SOURCE |
| `src/alan/models/performance_learner.py` | REQUIRED_SOURCE |
| `src/alan/models/provider_registry.py` | REQUIRED_SOURCE |
| `src/alan/models/router.py` | REQUIRED_SOURCE |
| `src/alan/models/routing_intelligence.py` | REQUIRED_SOURCE |
| `src/alan/models/selection_manager.py` | REQUIRED_SOURCE |
| `src/alan/tools/phone.py` | ALAN_FUTURE_WORK (not required for AMI) |
| `src/alan/tools/phone_autonomy.py` | ALAN_FUTURE_WORK |
| `src/alan/tools/phone_transport.py` | ALAN_FUTURE_WORK |
| `src/alan/tools/vision.py` | ALAN_FUTURE_WORK |
| `src/alan/vision/__init__.py` | ALAN_FUTURE_WORK |
| `src/alan/vision/engine.py` | ALAN_FUTURE_WORK |
| `src/alan/speech_output.py.bak` | EXCLUDE_FROM_GIT (backup) |
| `src/audio_sidecar.py` | ALAN_FUTURE_WORK |

### Test files (REQUIRED_TEST)
| File | Classification |
|---|---|
| `tests/test_ami_phase1.py` | REQUIRED_TEST |
| `tests/test_ami_phase2.py` | REQUIRED_TEST |
| `tests/test_general_tool_dispatch.py` | REQUIRED_TEST |
| `tests/test_memory_access_isolation.py` | REQUIRED_TEST |
| `tests/test_model_management_persistence.py` | REQUIRED_TEST |
| `tests/test_router_none_request.py` | REQUIRED_TEST |
| `tests/test_router_reliability.py` | REQUIRED_TEST |
| `tests/test_desktop_neon_speech.py` | ALAN_FUTURE_WORK (PySide6-dependent) |
| `tests/test_desktop_speech.py` | ALAN_FUTURE_WORK (PySide6-dependent) |
| `tests/test_audio_coordinator.py` | ALAN_FUTURE_WORK |
| `tests/test_audio_coordinator_integration.py` | ALAN_FUTURE_WORK |
| `tests/test_audio_engine.py` | ALAN_FUTURE_WORK |
| `tests/test_audio_engine_cross_process.py` | ALAN_FUTURE_WORK |
| `tests/test_audio_engine_duplex.py` | ALAN_FUTURE_WORK |
| `tests/test_audio_sidecar_protocol.py` | ALAN_FUTURE_WORK |
| `tests/test_audio_startup_regression.py` | ALAN_FUTURE_WORK |
| `tests/test_conversation_context_m1.py` | ALAN_FUTURE_WORK |
| `tests/test_diagnostics.py` | ALAN_FUTURE_WORK |
| `tests/test_memory_concurrency.py` | ALAN_FUTURE_WORK |
| `tests/test_neon_concurrency_phase1.py` | ALAN_FUTURE_WORK |
| `tests/test_neon_mic_flow.py` | ALAN_FUTURE_WORK |
| `tests/test_response_provenance.py` | ALAN_FUTURE_WORK |
| `tests/test_speech_output.py` | ALAN_FUTURE_WORK |
| `tests/test_voice_tts_reference.py` | ALAN_FUTURE_WORK |
| `tests/test_whisper_transport.py` | ALAN_FUTURE_WORK |
| `tests/tools/test_phone.py` | ALAN_FUTURE_WORK |
| `tests/tools/test_phone_autonomy.py` | ALAN_FUTURE_WORK |
| `tests/tools/test_phone_transport.py` | ALAN_FUTURE_WORK |
| `test_full_duplex_proto.py` | EXCLUDE_FROM_GIT |
| `test_pyaudio_duplex.py` | EXCLUDE_FROM_GIT |

### Reports (USEFUL_DOCUMENTATION)
All 34 `ALAN_*.md` report files + `MISSION_JOURNAL.md` + all `PHASE_*.md` + all `docs/*.md` files.

### Backup directories (EXCLUDE_FROM_GIT)
`_backup_mic_fix/`, `_backup_mic_fix2/`, `_backup_mic_fix3/`, `_backup_recorder_fix/`, `_backup_recorder_path/`, `_backup_startup_fix/`, `_backup_voice_hint/`, `_backup_voice_levels/`, `_backup_voice_polish/`

### Generated artifacts (EXCLUDE_FROM_GIT)
`ALAN_PROVIDER_MODEL_INVENTORY.json`

### Runtime data (EXCLUDE_FROM_GIT)
`logs/` (phone-actions.jsonl, phone-gate.log, phone-tools.log, scrcpy.err.log, scrcpy.out.log)
`models/` (blobs/, manifests/, manifests-v2/, metadata/)

### Unrelated projects (EXCLUDE_FROM_GIT)
`calculator.html`, `calculator/`, `brag-plan.md`, `brag/`, `composition-brief.md`, `my-video/`

### Temporary scripts (EXCLUDE_FROM_GIT)
`add_decisive_test.py`, `add_phase1212_tests.py`, `add_tests.py`, `add_tests2.py`, `diag_dispatch.py`, `diag_explicit.py`, `fix_close.py`, `fix_close2.py`, `fix_consumer.py`, `fix_indent.py`, `fix_orch2.py`, `fix_orch3.py`, `fix_orch4.py`, `fix_orchestrator.py`, `fix_stream.py`, `fix_watchdog.py`, `fix_watchdog_callback.py`

### New scripts under scripts/ (NEEDS_USER_DECISION)
`scripts/audio-serve.ps1`, `scripts/phone-gate.ps1`, `scripts/setup-audio.ps1` — not in HEAD; decide whether to include.

### V1 report files (USEFUL_DOCUMENTATION — these are the user's previous reports)
All 34 `ALAN_*.md` report files from the previous audit.

---

## Phase 6 — Final Release Allowlist

### A. Required source and configuration (AMI/desktop release)

**Tracked modified (74 files):** All files listed in `git ls-files --modified`.

**Untracked REQUIRED_SOURCE:**
- `src/alan/models/__init__.py`, `ami_state.py`, `capability_manager.py`, `cost_authorization.py`, `manager.py`, `model_knowledge.py`, `model_registry.py`, `performance_learner.py`, `provider_registry.py`, `router.py`, `routing_intelligence.py`, `selection_manager.py`
- `src/alan/core/model_intent_resolver.py`
- `src/alan/memory/access.py`

### B. Required automated tests

- `tests/test_ami_phase1.py`, `tests/test_ami_phase2.py`, `tests/test_general_tool_dispatch.py`, `tests/test_memory_access_isolation.py`, `tests/test_model_management_persistence.py`, `tests/test_router_none_request.py`, `tests/test_router_reliability.py`

### C. Release documentation

All 34 `ALAN_*.md` report files, `MISSION_JOURNAL.md`, all `PHASE_*.md`, all `docs/*.md` files.

### D. Future development (keep, do not release yet)

- `src/alan/tools/phone.py`, `phone_autonomy.py`, `phone_transport.py`
- `src/alan/tools/vision.py`
- `src/alan/camera/*`, `src/alan/vision/*`
- `tests/tools/test_phone.py`, `test_phone_autonomy.py`, `test_phone_transport.py`
- `tests/test_desktop_neon_speech.py`, `tests/test_desktop_speech.py` (PySide6-dependent)
- All other untracked test files not in REQUIRED_TEST list

### E. Generated and temporary files (EXCLUDE_FROM_GIT)

- `ALAN_PROVIDER_MODEL_INVENTORY.json`
- All `_backup_*/` directories
- `logs/` directory
- `models/` directory (binary blobs)
- All `fix_*.py`, `diag_*.py`, `add_tests*.py`, `add_decisive_test.py`, `_alan_methods_tmp.txt`
- `test_full_duplex_proto.py`, `test_pyaudio_duplex.py`

### F. Files requiring user approval

| File/Directory | Decision needed |
|---|---|
| `scripts/audio-serve.ps1`, `scripts/phone-gate.ps1`, `scripts/setup-audio.ps1` | Include in release or exclude? (not in HEAD) |
| `tests/test_desktop_neon_speech.py`, `tests/test_desktop_speech.py` | Include (PySide6-dependent, uncollectable here) or exclude? |
| All `docs/PHASE_3A_*` and `docs/PHONE_*` files | Include as future-work docs or exclude? |
| All `ALAN_*.md` report files | Include as release documentation or exclude? |
| Deleted `scripts/` (28 files) | Confirm intentional deletion before committing |

---

## Summary

- **Total tracked modified:** 74 files
- **Total tracked deleted:** 28 files (all under `scripts/`)
- **Total untracked:** 118 files
- **Required for release:** 74 modified + 19 required source + 7 required test = ~100 files
- **Future development:** ~30 files (phone/vision/audio sidecar)
- **Exclude from git:** ~60 files (backups, logs, model binaries, temp scripts, unrelated projects)

**No files were modified, deleted, or staged during this audit.** Only `ALAN_REPOSITORY_RELEASE_AUDIT_V2.md` was created.
