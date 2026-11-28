# Alan — Architecture Assessment

## Strengths

| Strength | Technical Justification |
|----------|------------------------|
| **Gate-first design** | Permission gate never skipped; every capability checked before execution (orchestrator.py). Denial degrades plan instead of crashing, ensuring chat turn always progresses. |
| **Sidecar pattern for voice** | Whisper-flow and TTS servers run in isolated Python environments (ADR-003). Prevents main process crashes from voice I/O. Enables different model sizes (Piper ~150 MB vs OmniVoice ~2.5 GB). |
| **Single composition root** | `src/alan/runtime.py` builds entire system from Settings in dependency order. Exactly one place where wiring is decided; no module reaches around another's internals. |
| **Degrade, don't raise** | All failures return `AgentResult(success=False, reason="...")`. Chat turn must degrade rather than crash. Safer unattended operation. |
| **Memory decision gate** | Only proposals that clear importance bar are persisted. Transcript not automatic memory. Prevents memory bloat and noisy long-term storage. |
| **Model routing with failover** | Router selects LLM, may fail over between backends. No assumption about which model answers. |
| **Event-bus tracing** | JSONL-based event bus records all activity. Debugging, auditing, and recovery all trace through same mechanism. |
| **Tool registry pattern** | Centralized tool discovery and invocation. Explicit capability-to-tool mapping (`_CAPABILITY_HANDLERS`). |
| **Heuristic planner** | Converts user requests to step-by-step plans without requiring full LLM parse each time. Efficient for common patterns. |
| **Knowledge store flexibility** | Multiple memory backends (json_store, local_store, cognee, mem0). Can start simple and upgrade. |

## Technical Debt

| Debt Item | Impact | Recommendation |
|-----------|--------|----------------|
| **Whisper-flow sidecar dependency** | External git-ignored vendor directory (`HOME/vendor/whisper-flow`). Manual setup; not reproducible on fresh clone. | Abstract sidecar setup into scripts; document ALAN_HOME configuration. |
| **Piper/TTS version pinning** | TTS server scripts (`scripts/tts-serve.ps1`) choose engine unknown to voice.py. Switches cost differently but no dynamic selection. | Add engine selection interface; preserve Piper as fallback. |
| **Hardcoded path assumptions** | `HOME` resolved from file location or `ALAN_HOME` env var. Edge cases with symlinks/relocated repos. | Test path resolution across more environments. |
| **Limited LLM provider support** | Known providers listed in config; adding new providers requires code changes. | Make provider config more dynamic (TOML/JSON file). |
| **No vector search by default** | Memory backends lack semantic search; requires cognee/mem0 optional deps. | Consider embedding a lightweight vector store (e.g., sentence-transformers) as default. |
| **Browser sidecar not fully realized** | `tools/browser/` exists but sidecar pattern not fully implemented like voice. | Either implement full sidecar pattern or remove browser TODOs. |
| **Version coupling** | Root `package.json` (v0.1.0) and git tag may not match. Version management informal. | Formalize versioning scheme; add version validation. |
| **Limited OS support documented** | Windows-optimized (`os: [win32]` in package.json); macOS/Linux support implied but less tested. | Add cross-platform testing CI; document platform limitations. |

## Bottlenecks

| Bottleneck | Description |
|------------|-------------|
| **Sidecar startup latency** | Whisper-flow and TTS servers are separate processes that need to be started. First-turn latency includes sidecar initialization (~2-5 seconds). |
| **Memory relevance scoring** | Embedding generation and similarity comparison on every memory retrieval. Can be slow with large histories. |
| **Planner evaluation** | HeuristicPlanner must evaluate every capability against every plan step. Complex plans may have O(n*m) evaluation. |
| **Model router failover delay** | If primary LLM fails, router attempts fallback. Delay depends on provider response times. |
| **Permission gate per-capability** | Every single capability in a plan is checked against the gate. Deeply nested plans with many tools can add overhead. |

## Risks

| Risk | Probability | Mitigation |
|------|-------------|------------|
| **Sidecar crashes bring down CLI** | Medium | Sidecar processes are separate; should not affect main CLI. But if they share pipes/ports, could cascade. |
| **Memory bloat from unfiltered transcript** | Low | Memory decision gate mitigates, but edge case if gate misclassifies importance. |
| **Provider API changes break routing** | High | LLM provider APIs change frequently. Router abstractions help but may not cover all changes. |
| **Voice protocol version drift** | Low | PROTOCOL_VERSION = 1 hardcoded; vendor clones may diverge. |
| **Dependency hell with optional deps** | Medium | Multiple memory backends (cognee, mem0) compete; version conflicts possible. |
| **Windows-only optimizations blindside other platforms** | Medium | `os: [win32]` in package.json; features may work on macOS/Linux but untested. |
| **Long-running session memory exhaustion** | Low | No automatic trimming of old sessions; depends on user deleting session files. |

## Improvement Opportunities

| Priority | Opportunity | Technical Justification |
|----------|-------------|------------------------|
| **P0** | **Standardize sidecar management** | Abstract whisper-flow/TTS server startup into reusable scripts. Add health checks. Enable dynamic engine selection (Piper vs OmniVoice). |
| **P0** | **Add vector memory as default** | Lightweight semantic memory (sentence-transformers + SQLite JSON) replaces need for optional cognee/mem0. Improves long-term recall. |
| **P1** | **Formalize plugin system** | Beyond tool registry, enable third-party Alan plugins. Core idea: register capability → tool mapping at runtime via entry points. |
| **P1** | **Cross-platform path resolution** | Test and fix path handling on macOS and Linux. Remove Windows-only assumptions where possible. |
| **P1** | **Enhance planner with LLM assistance** | Current heuristic planner good for common patterns; augment with LLM-generated plans for complex requests. |
| **P2** | **Vision/LLM multimodal capability** | Add screen/capture understanding. Could use Ollama vision or local multimodal models. |
| **P2** | **Real-time voice pipeline** | Explore low-latency conversation pipeline. Currently optimized for turn-by-turn, not streaming. |
| **P2** | **Agent persistence across sessions** | Currently each `ask()` is stateless within session. Enable agent memory that persists across sessions via long-term memory. |
| **P3** | **Formal versioning scheme** | Adopt semver. Add version validation on startup. Update CHANGELOG.md on each release. |

## VoiceStudio Integration Analysis

### VoiceStudio Capabilities (from audit)

| Category | Capability | Status |
|----------|------------|--------|
| **TTS Engines** | 100+ engines (Kokoro, CSM, Dia, Qwen3-TTS, Chatterbox, MeloTTS, OuteTTS, Spark, Higgs-Audio, Voxtral, etc.) | Fully implemented |
| **Voice Cloning** | Zero-shot voice cloning, profile management | Fully implemented |
| **ASR** | WhisperX, faster-whisper, sherpa-onnx | Fully implemented |
| **Dubbing** | 646-language dubbing pipeline | Fully implemented |
| **MCP Server** | Standardized API for all capabilities | Fully implemented |
| **Model Management** | Auto-download, caching, GPU/CPU detection | Fully implemented |
| **Audio Processing** | FFmpeg, audio DSP, watermarking, segmentation | Fully implemented |

### Integration Scenarios

| Scenario | Feasibility | Technical Details |
|----------|-------------|-------------------|
| **VoiceStudio as Alan's TTS backend** | **High** | VoiceStudio's MCP server could replace Alan's TTS sidecar. Access 100+ engines through standardized API. Alan's permission gate could control which engines user can select. |
| **VoiceStudio ASR instead of whisper-flow** | **Medium** | Requires MCP client in Alan. Benefits: more engine variety, better language support. Trade-offs: larger dependency, different latency characteristics. |
| **Voice cloning for Alan's voice output** | **High** | VoiceStudio's voice cloning could create personal voice profiles for Alan's `say()` output. Preserve Piper as lightweight fallback. |
| **Dubbing/multilingual for Alan responses** | **Medium** | VoiceStudio's 646-language dubbing could translate Alan's responses. Complexity: adds translation layer, may not be real-time. |
| **MCP integration layer** | **High** | VoiceStudio's MCP server + Alan's permission gate = standardized capability access. Alan asks "do X", gate checks permission, MCP server runs in sidecar. |
| **Shared model storage** | **Medium** | Both use HuggingFace models. Could share `~/.cache/huggingface/`. Risk: different model versions, caching overhead. |
| **VoiceStudio as independent sidecar** | **High** | VoiceStudio's desktop app could run separately; Alan sends MCP requests over localhost. Clean separation but network overhead. |

### Recommended Integration Design

```
Alan  ←MCP→  VoiceStudio Sidecar
  │           │
  │  permission gate│
  ▼           ▼
"Say hello"→  VoiceStudio: "clone_voice" or "tts"  ←→  Audio output
```

**Key design decisions:**
1. **VoiceStudio runs as MCP sidecar** (similar to Alan's whisper-flow/TTS sidecars)
2. **Access through Alan's permission gate** — user approves engine selection first run
3. **Piper preserved as lightweight fallback** — for low-resource machines or when VoiceStudio unavailable
4. **Dynamic engine selection** — user can choose TTS engine per-request or set default
5. **Shared model cache** — reuse HuggingFace cache; Alan and VoiceStudio both download to same location
6. **Fallback chain** — Piper → selected VoiceStudio engine → default TTS

### Integration Risks

| Risk | Mitigation |
|------|------------|
| **VoiceStudio crashes/becomes unavailable** | Graceful degradation to Piper; explicit user notification; MCP timeout + fallback |
| **Model version conflicts** | Both point to same HF cache; pin versions in config; separate cache dirs as option |
| **Permission gate overload** | User asked once per engine type, not per request. Cache approval decisions. |
| **Latency overhead** | MCP request-response adds ~100ms. Only for voice output, acceptable. |
| **Memory/CPU resource contention** | Alan's sidecars already manage this; VoiceStudio sidecar similar pattern. |

### Recommendation

**Integrate VoiceStudio as Alan's primary TTS/ASR engine backend** with Piper as fallback. This gives Alan:
- 100x more TTS voice options
- Voice cloning capability
- Multilingual support (646 languages)
- No API keys or cloud dependencies
- Standardized MCP interface for future extensions

Integration complexity: **Medium** (estimated 2-3 weeks for MCP client + permission gate integration)
Value: **Very High** (transforms Alan from basic assistant to voice cloning/dubbing studio)