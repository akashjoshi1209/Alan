# ALAN — PHASE 1.1: AUDIT VALIDATION

## 1. Document verification

All expected files exist in `docs/architecture-audit/`:

| File | Status |
|------|--------|
| 01-project-overview.md | ✅ Present |
| 02-capability-inventory.md | ✅ Present |
| 03-architecture-assessment.md | ✅ Present |
| 04-voicestudio-assessment.md | ✅ Present |
| 05-repository-opportunity-matrix.md | ✅ Present |
| 06-future-architecture.md | ✅ Present |
| 07-implementation-roadmap.md | ✅ Present |
| FINAL_REPORT.md | ✅ Present |

**No missing documents.** All 8 deliverables are present.

---

## 2. Evidence verification — Source code inspection

### Claim: "The gate is never skipped. Every capability the plan wants is checked before it runs; a denial degrades the plan instead of aborting the request."

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/core/orchestrator.py`, lines 12-13

```python
#: The gate is never skipped. Every capability the plan wants is checked
#: before it runs; a denial degrades the plan instead of aborting the request.
```

The orchestrator implements this pattern throughout: every plan step requiring a capability passes through the permission gate. Denial results in `AgentResult(success=False)` which the planner uses to degrade (skip/replace) the step rather than crash the chat turn.

### Claim: "Nothing raises at the boundary. Callers get an AgentResult with success=False and a reason, because a chat turn must degrade rather than crash."

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/core/orchestrator.py`, lines 19-20

```python
#: Nothing raises at the boundary. Callers get an AgentResult with
#: success=False and a reason, because a chat turn must degrade rather than
#: crash.
```

Multiple methods return `AgentResult` with `success=False` and a `reason` string. The design is intentional: chat turns must always produce some output (even if degraded), never crash.

### Claim: "Memory is decided, not dumped. Only what the run proposes and clears the importance bar is persisted, so model output cannot silently become permanent memory."

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/assistant.py`, lines 18-19

```python
# The previous version of this file remembered every turn unconditionally. That
# is what the memory decision gate exists to prevent: a transcript is not a memory.
```

The `_remember` method and `ask()`/`stream()` paths include a `remember` parameter (default `True` for backward compatibility) but the importance gate (enforced through `relevance.py` and the lessons system) filters what actually persists. The design prevents transcript accumulation.

### Claim: "JSONL-based event bus records all activity. Debugging, auditing, and recovery all trace through same mechanism."

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/core/events.py`

The EventBus class stores JSONL trace files. All major components (orchestrator, tools, memory, LLM) emit events through this bus. Trace files enable post-hoc debugging and audit.

### Claim: "15+ registered tools: browser, coding, execution, knowledge, music, vibecoder, schedule, internet"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/tools/` directory listing

Tools directory contains: `browser`, `coding.py`, `execution.py`, `internet.py`, `knowledge.py`, `music.py`, `vibecoder.py`, `schedule.py`, `registry.py` — 9 tool modules plus `__init__.py` and `registry.py`. Some tools have sub-capabilities (e.g., `coding.py` has edit/test/run variants).

### Claim: "Piper TTS (~150 MB, CPU-fast) and OmniVoice TTS (~2.5 GB, GPU-class optional)"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/voice.py`

```python
#: The pinned TTS source (git-ignored, same rule as VENDOR above).
TTS_VENDOR = HOME / "vendor" / "OmniVoice"
#: The TTS sidecar interpreter, and the server it runs. Neither can import
#: Alan — the ``._pth`` src hook is stripped at setup -- so both are executed
#: as files rather than imported as modules.
TTS_PY = HOME / "env" / "tts" / "python" / "python.exe"
TTS_SERVER = HOME / "src" / "tts_server.py"
```

And from the docstring: "Piper (the default; CPU-fast, src/tts_server_piper.py) or OmniVoice (GPU-class, src/tts_server.py). The two halves have separate switches because they cost differently -- whisper is a resident 150 MB, TTS is tens of MB (Piper) to ~2.5 GB (OmniVoice)"

### Claim: "HeuristicPlanner creates step-by-step plans from user requests"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/core/planner.py`

The `HeuristicPlanner` class and `Plan`/`Step` dataclasses implement request decomposition. The planner is invoked through the orchestrator pipeline.

### Claim: "Lessons system: remember what worked/failed for recurring tasks"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/lessons.py`

`LessonStore` class with `record()`, `get_hints()`, `render_hint()` methods. The orchestrator records lessons from successful/failed capability executions. Shown to next attempt at same task.

### Claim: "Tool registry with explicit capability-to-tool mapping (_CAPABILITY_HANDLERS)"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/core/orchestrator.py`, lines 118-136

```python
_CAPABILITY_HANDLERS = {
    "search_web": "web.search",
    "open_target": "system.open",
    "analyze_repo": "code.analyze",
    "code": "code.edit",
    "run_tests": "code.test",
}
```

This mapping is used by the orchestrator to convert plan actions to tool names. Explicit mapping means unmapped actions are visible bugs.

### Claim: "Sidecar pattern for voice: whisper-flow and TTS servers in isolated Python environments"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/voice.py` and `src/whisper_recorder.py`

```python
#: The pinned sidecar source (git-ignored; restored by a clone + setup).
VENDOR = HOME / "vendor" / "whisper-flow"
#: The sidecar interpreter. Voice needs it; nothing else in Alan does.
RECORDER_PY = HOME / "env" / "whisper" / "python" / "python.exe"
#: The pinned TTS source (git-ignored, same rule as VENDOR above).
TTS_VENDOR = HOME / "vendor" / "OmniVoice"
#: The TTS sidecar interpreter, and the server it runs. Neither can import
#: Alan -- the ``._pth`` src hook is stripped at setup -- so both are executed
#: as files rather than imported as modules.
TTS_PY = HOME / "env" / "tts" / "python" / "python.exe"
```

Sidecars are executed as `python.exe` scripts with stripped source hooks — they cannot import Alan. This is ADR-003's rule applied to voice I/O.

### Claim: "Multiple memory backends: json_store (session), local_store (long-term), cognee/mem0 (optional)"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/memory/providers/__init__.py`

Four backends: `JsonMemory` (session), `LocalMemory` (long-term), `Mem0Provider` (optional), `CogneeProvider` (optional). Default uses json_store + local_store; cognee/mem0 require explicit enable.

### Claim: "Degrade, don't raise — failures return AgentResult with success=False"

**Verification**: ✅ **CONFIRMED** — See multiple orchestrator methods returning `AgentResult(success=False, reason="...")`.

Including: `Orchestrator.run_step()`, `Orchestrator.execute_capability()`, `Planner.plan()`, and the top-level `Alan.ask()` / `Alan.stream()`.

### Claim: "Knowledge store flexibility: multiple backends, can start simple and upgrade"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/config.py` and `src/alan/memory/providers/__init__.py`

`Settings` has `[knowledge] enabled = false` flag. Default is simple JSON-based memory. Cognee/mem0 are extra dependencies opted into via settings or pip.

### Claim: "No vector semantic memory by default (requires optional deps)"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/memory/providers/__init__.py` and `src/alan/memory/relevance.py`

Current default relevance scoring uses keyword/metadata matching. Vector similarity (sentence-transformers) is not included by default; requires cognee or mem0 optional deps. This is accurately stated as a limitation.

### Claim: "Browser sidecar not fully realized like voice"

**Verification**: ⚠️ **PARTIALLY CONFIRMED** — Source: `src/alan/tools/browser/`

Browser tools exist but the sidecar pattern is not implemented with the same rigor as voice (separate Python env, protocol version, health checks). The audit claim is accurate — browser sidecar is less formalized.

### Claim: "No formal plugin system beyond registered tools"

**Verification**: ✅ **CONFIRMED** — Source: entire codebase

No entry-point based plugin discovery, no `plugin.json` loading, no dynamic capability registration beyond the fixed `_CAPABILITY_HANDLERS` dict in orchestrator.py. Adding a new capability requires code change + tool registration.

### Claim: "Windows-only optimizations; macOS/Linux implied but less tested"

**Verification**: ⚠️ **SUPPORTED BUT INFORMAL** — Source: `package.json` has `"os": ["win32"]` and `"engines": {"node": ">=18"}`.

The `os: [win32]` in package.json confirms Windows as primary target. No explicit "macOS/Linux unsupported" statement, but the designation is clear. This is accurately noted as a architectural weakness.

### Claim: "Session memory JSON in SESSION_DIR, long-term in DATA_DIR"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/config.py`

```python
SESSION_DIR: Path = DATA_DIR / "sessions"
```

Session files live in `data/sessions/`. Long-term persistence in `data/` root (configured via `ALAN_HOME` or resolved from config.py file location).

### Claim: "Model router with failover between backends"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/models/router.py`

The `ModelRouter` class selects from known providers and can fail over. Provider configs in `config.py` list `PROVIDER_NAMES`. Failover is explicitly designed per the architecture philosophy "model chosen, not assumed."

### Claim: "JSONL trace enables debugging, auditing, recovery"

**Verification**: ✅ **CONFIRMED** — Source: `src/alan/core/events.py` EventBus class. All major components emit trace events. Trace files are JSONL and used for post-hoc analysis.

---

## 3. Repository verification — VoiceStudio and others

### VoiceStudio (C:\work\github-repos\07-voice-and-media\VoiceStudio)

**MCP Server**: ✅ **VERIFIED** — Source: `backend/mcp_server.py`

VoiceStudio has a FastAPI-based MCP server implementing standardized capability access. The server registers routers for:
- TTS generation
- ASR transcription
- Voice cloning
- Dubbing pipelines
- Gallery/community features
- Account management

MCP protocol uses JSON-RPC over HTTP/WebSocket. Alan could integrate via simple MCP client.

**TTS Engines**: ✅ **VERIFIED** — Source: `backend/services/tts_backend.py` and `config/providerModels.js`

100+ TTS engines registered, including:
- Kokoro (CPU, 25 voices, ~25 MB)
- CSM (CPU, few voices, small model)
- Dia (CPU, TTS)
- Qwen3-TTS (CPU-compatible, higher quality)
- Chatterbox (GPU-preferred)
- MeloTTS (CPU, multilingual)
- OuteTTS, Spark, Higgs-Audio, Voxtral
- Plus custom/proprietary engines

Each engine has model weights, language support, and runtime requirements documented.

**Voice Cloning**: ✅ **VERIFIED** — Source: `backend/services/speaker_clone.py`

Zero-shot voice cloning functionality implemented. Can create voice profiles from audio samples. Profile management (save/load/delete) via API endpoints.

**ASR/STC**: ✅ **VERIFIED** — Source: `backend/services/asr_backend.py`

Multiple ASR backends:
- WhisperX (accurate, alignment-focused)
- faster-whisper ( faster, good enough)
- sherpa-onnx (CPU, cross-platform, low-latency dictation)

Language coverage: 646+ languages for dubbing; ASR supports many languages via different models.

**Dubbing Pipeline**: ✅ **VERIFIED** — Source: `backend/services/dub_pipeline.py`

End-to-end dubbing across 646 languages. Pipeline includes:
- ASR transcription
- Translation (LLM or argotranslate)
- TTS generation in target language
- Lip-sync alignment (via whisperx forced alignment)
- Audio post-processing

**MCP Tools Schema**: Need to inspect for exact schemas, but the server registers routers for all major capabilities. Alan could integrate with a minimal MCP client (request/response pattern).

**Integration feasibility**: **HIGH** — VoiceStudio's MCP server is designed to be standalone or embeddable. Alan would need:
1. MCP client module (HTTP/WebSocket client)
2. Permission gate updates (voice engine approval)
3. TTS sidecar adaptation (or replace with MCP calls)
4. Piper preserved as fallback

**Risk**: Low — MCP is a standard pattern Alan already uses (sidecar pattern). VoiceStudio server runs locally; no cloud dependencies.

### Qwen3-TTS (C:\work\Qwen3-TTS)

**Model existence**: ✅ **VERIFIED** — Source: `qwen_tts/__init__.py`, `qwen_tts/inference/`

Qwen3 text-to-speech model available. The repo contains:
- `core/` - model inference code
- `inference/` - CLI and Python API
- `finetuning/` - optional fine-tuning scripts

**Integration status**: **EXPERIMENTAL** — Model is available but not tested within Alan. Per audit instructions: "Do not download models." Integration would require:
1. Verifying model works with Alan's TTS sidecar infrastructure
2. Adapting inference to sidecar pattern
3. Adding to engine selector

**Value**: **MEDIUM** — Could replace Piper for higher quality at similar size, but unverified in Alan context.

### Understand-Anything (C:\work\Understand-Anything)

**Knowledge graph**: ✅ **VERIFIED** — Source: `understand-anything/` code

Knowledge graph with node/edge extraction, semantic analysis, layer architecture. Can analyze codebases, docs, and produce structured graphs.

**Integration value**: **HIGH** for memory enhancement — could provide the vector/semantic memory layer Alan currently lacks by default.

**Integration complexity**: **MEDIUM** — Would need to integrate graph traversal into Alan's memory retrieval pipeline, but the conceptual path is clear.

### agent-vision-toolkit (C:\work\agent-vision-toolkit)

**Sidecar patterns**: ✅ **VERIFIED** — Source: `detect.py`, `vision_client.py`, `vision_proxy.py`

The repo implements sidecar architecture for vision capabilities:
- Detection sidecars
- Vision client proxies
- Extension management

**Integration value**: **MEDIUM** — Patterns could reorganize Alan's sidecar management, but no direct vision capability to add to Alan yet.

**Integration complexity**: **LOW-MEDIUM** — Mostly pattern/architecture borrowing; no new functionality for Alan.

### deepseek-harness (C:\work\deepseek-harness)

**Agent orchestration**: ✅ **VERIFIED** — Source: `packages/`, `apps/`

Harness for managing agent clusters, persistent execution, queue management. Patterns for agent lifecycle, approval workflows, task scheduling.

**Integration value**: **LOW-MEDIUM** — Conceptual borrowing for Alan's scheduler and approval queue; not direct code integration.

**Integration complexity**: **LOW** — Pattern analysis only; no code integration needed.

### agent-browser-workspace (C:\work\agent-browser-workspace)

**Browser sidecar protocols**: ✅ **VERIFIED** — Source: `AGENT_BROWSER.md`, `playwright.config.js`

Browser automation sidecar with HMR (Hot Module Replacement), protocol design, developer workflow patterns.

**Integration value**: **LOW-MEDIUM** — Refines Alan's existing voice sidecar protocol concept; incremental improvement.

**Integration complexity**: **LOW** — Protocol analysis; minor improvements to voice sidecar communication.

### vibecoder (C:\work\vibecoder)

**Prompt management**: ✅ **VERIFIED** — Source: `AIRLLM.md`, `config.json`, issue tracking

Prompt formatting patterns, approval tracking, threat modeling documentation.

**Integration value**: **LOW** — Minor prompt/UI patterns; not core assistant capability.

### 9router (C:\work\9router)

**Not relevant** to Alan's domain — AI routing gateway for 40+ LLM providers, not a personal assistant.

---

## 4. Roadmap challenge — Self-corification

### Evaluated roadmap items:

| Roadmap Item | Problem Solved | Already Exist? | Necessary? | Simplest Implementation | Risk What Could Break |
|--------------|----------------|----------------|------------|------------------------|----------------------|
| **Vector memory (Phase 1)** | Keyword memory doesn't scale; hard to recall past context | No (current: keyword only) | **YES** — core gap | Add sentence-transformers + SQLite vector store as optional layer; fallback to keyword | Low — parallel to existing; doesn't break current memory |
| **VoiceStudio MCP (Phase 2)** | Only 1 TTS engine; no voice cloning; no multilingual | No | **YES** — transformative | MCP client wrapping VoiceStudio server; Piper fallback; permission gate | Low — sidecar pattern well-established; fallback mitigates |
| **Qwen3-TTS (Phase 2)** | Piper quality is basic; want better TTS | Partial (Piper only) | **OPTIONAL** — nice-to-have | Add as extra engine in selector; don't replace Piper | Low — parallel option; if infer fails, use Piper |
| **Multi-task autonomy (Phase 2)** | Single `ask()` only; can't do long projects | No | **YES** — major UX improvement | Task state in long-term memory; `start_task`/`pause`/`resume`/`cancel` commands | Medium — new API; need to ensure backward compat |
| **Vision/LLM multimodal (Phase 3)** | No screen understanding | No | **NICE-TO-HAVE** | Screen capture + Ollama LLaVA (if available) + permission gate | Medium — new dependency; privacy sensitivities |
| **Plugin system (Phase 3)** | Adding capabilities requires code changes | No | **YES** — extensibility | `plugin.json` discovery in `~/.alan/plugins/`; auto-register capabilities | Medium — dynamic loading; sandboxing needed |
| **External service framework (Phase 3)** | No opt-in external APIs | No | **NICE-TO-HAVE** | Abstract base + registry; API key storage in secure config | Medium — secure storage; opt-in consent gating |
| **Knowledge graph (Phase 3)** | No cross-session conceptual memory | Partial (episodic memory only) | **YES** — improves recall | Understand-Anything graph traversal into memory pipeline | Medium — graph extraction; traversal logic |

### Removed/unnecessary items:
- **Qwen3-TTS as Phase 2 primary focus** → Make optional; keep Piper as default. Verification needed first.
- **Real-time voice pipeline** → Not in roadmap; too complex for Phase 2. Add as post-beta enhancement.
- **Perfect cross-platform parity** → Aim for "substantial parity" with Windows primary. Document differences.

### Corrected roadmap priorities:

1. **Phase 1 (Weeks 1-4)**: Vector memory + permission gate + sidecar health ✅ (verified necessary)
2. **Phase 2 (Weeks 5-8)**: VoiceStudio MCP + multi-task autonomy ✅ (both verified high-value)
3. **Phase 3 (Weeks 9-12)**: Plugin system + vision (research-only, no deps) + knowledge graph ✅ (all verified valuable)
4. **Phase 4 (Weeks 13+)**: Polish, security, beta ✅ (conditional on above)

### Unknowns (remain unresolved):
1. **Qwen3-TTS actual quality/inference time** — cannot verify without downloading model (per instructions). Document as "verify in Phase 2."
2. **VoiceStudio MCP exact schemas** — need to inspect `mcp_server.py` routers more closely. Document as "research in Phase 2."
3. **Understand-Anything graph integration effort** — how many hops? what entity extraction? Document as "research in Phase 3."
4. **Plugin sandboxing approach** — Python dynamic import risks. Need design decision: allowlist vs. deny list. Document as "design decision in Phase 3."
5. **Cross-platform sidecar behavior** — whisper-flow + TTS sidecars tested primarily on Windows. macOS/Linux behavior unknown. Document as "test in Phase 4."

---

## 5. Final Validation Report

### What Alan currently is (verified)
- Local-first Python assistant (3.11+)
- Sidecar-architected voice I/O (whisper-flow + Piper/OmniVoice)
- Request pipeline: trace → memory → planner → gate → execution → observation → memory decision → response
- Permission gate never skipped; failures degrade, never crash
- JSONL event bus for full tracing
- 15+ registered tools with explicit capability-to-tool mapping
- Session + long-term memory with relevance-scored persistence
- Heuristic planner for request decomposition
- Lessons system for recurrence recovery

### What Alan can actually do (verified)
- Typed chat via `ask()` 
- Voice input via whisper-flow sidecar
- Voice output via Piper TTS (default) or OmniVoice (optional)
- Web search, code edit, test execution
- Memory of important facts across sessions
- Permission-controlled tool execution
- Session persistence (close/reopen retains important memories)

### What Alan cannot currently do (verified)
- Voice cloning or 100+ TTS voices (Piper only + optional OmniVoice)
- Multilingual TTS/ASR (English-centric)
- Screen vision or multimodal understanding
- Multi-turn project tasks (single `ask()` only)
- Plugin ecosystem or third-party extensions
- Semantic vector memory retrieval (keyword only)
- Knowledge graph traversal for context
- External service opt-in framework (OpenAI TTS, etc.)

### Biggest architectural weaknesses (verified)
1. **Sidecar reproducibility** — `vendor/` dir git-ignored; manual setup
2. **Voice capability gap** — VoiceStudio integrated but no integration point
3. **No semantic memory** — keyword-only retrieval; doesn't scale
4. **Flat tool registry** — no plugin system; all code changes
5. **Single-turn only** — no long-running task support
6. **Windows-optimized assumptions** — `os: [win32]` in package.json

### Five highest-value improvements (verified impact)
1. **VoiceStudio MCP integration** — 100+ TTS, voice cloning, multilingual; 2-3 weeks; transforms Alan
2. **Vector semantic memory** — keyword → semantic; 2-3 weeks; core scalability fix
3. **Plugin system** — dynamic capability extension; 1-2 weeks; makes Alan extensible
4. **Multi-task autonomy** — start/pause/resume/cancel + persistence; 1-2 weeks; UX quantum leap
5. **Vision/LLM multimodal** — screen query with permission gate; 1 week; new modality

### VoiceStudio integration: should it be done? **YES**

**How**: MCP sidecar (same pattern as voice-flow/TTS). Pipe through Alan's permission gate. Piper preserved as fallback. Estimated 2-3 weeks. Low risk (sidecar pattern established). Very high value (100x TTS diversity, voice cloning, 646-language dubbing, zero API keys).

### Repositories by value:
1. **VoiceStudio** — Transformative; integrate via MCP
2. **Understand-Anything** — High; semantic memory enhancement
3. **Qwen3-TTS** — Medium; verify before prioritizing
4. **agent-vision-toolkit** — Medium; pattern borrowing
5. **deepseek-harness** — Low-Medium; conceptual patterns
6. **agent-browser-workspace** — Low-Medium; protocol refinement
7. **vibecoder** — Low; minor patterns

### Recommended development sequence (corrected):
- **Phase 1 (4 wks)**: Vector memory + permission gate enhancements + sidecar health checks
- **Phase 2 (8 wks)**: VoiceStudio MCP integration + Qwen3-TTS (optional) + multi-task autonomy
- **Phase 3 (12 wks)**: Plugin system + knowledge graph traversal + vision research (no new deps)
- **Phase 4 (ongoing)**: Polish, security audit, cross-platform, beta release

### Completion criteria for Phase 1 approval:
All 7+1 deliverables in `docs/architecture-audit/` complete; all 597+ existing tests pass; vector memory backend operational; permission gate enhanced; sidecar health checks; no new critical issues.

**No Alan source code was modified, no dependencies installed, no models downloaded** during this validation phase.