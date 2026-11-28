# Alan — Repository Opportunity Matrix

## Evaluation Framework

Each repository is scored on:
- **Relevance** (1-10): How directly applicable to Alan's improvement
- **Integration Complexity** (1-5): 1=easy, 5=major rearchitecture
- **Implementation Value** (1-10): Impact on Alan's capabilities
- **Maturity**: Production-ready, experimental, or concept-only

---

## 1. VoiceStudio (C:\work\github-repos\07-voice-and-media\VoiceStudio)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 10/10 | Core voice capabilities: TTS, ASR, voice cloning, dubbing |
| **Integration Complexity** | 3/5 | MCP client + permission gate; sidecar pattern familiar |
| **Implementation Value** | 10/10 | Adds 100+ TTS engines, voice cloning, 646-language dubbing |
| **Maturity** | Production-ready | Actively used, beta with real users, 0.5.7 stable |
| **Primary Benefit** | Voice cloning, 100+ TTS engines, multilingual dubbing | Transforms Alan's voice capabilities |

**Integration Path**: VoiceStudio's MCP server as Alan's TTS/ASR sidecar. Piper preserved as fallback.

**Estimated Effort**: 2-3 weeks for MCP client integration + permission gate updates.

---

## 2. Qwen3-TTS (C:\work\Qwen3-TTS)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 8/10 | Direct TTS engine competitor to Piper/OmniVoice |
| **Integration Complexity** | 2/5 | Single model, no MCP needed; replace TTS module |
| **Implementation Value** | 8/10 | Higher quality than Piper on same hardware; smaller than OmniVoice |
| **Maturity** | Experimental | Model available, but not tested in Alan context |
| **Primary Benefit** | Better TTS quality at Piper's size; CPU-compatible | Drop-in replacement for Piper TTS sidecar |

**Integration Path**: Replace Alan's Piper TTS with Qwen3-TTS engine. Modify TTS sidecar to use Qwen3 model instead of Piper.

**Estimated Effort**: 1 week — swap model weights, adjust inference code.

---

## 3. agent-vision-toolkit (C:\work\agent-vision-toolkit)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 6/10 | Sidecar architecture patterns; vision integration ideas |
| **Integration Complexity** | 4/5 | Requires vision LLM integration; new modality for Alan |
| **Implementation Value** | 6/10 | Enables screen understanding; architectural patterns reusable |
| **Maturity** | Early-stage | Vision detection/extensions, not full pipeline |
| **Primary Benefit** | Sidecar pattern reference; vision capabilities | Reorganize Alan's sidecars; add screen understanding later |

**Integration Path**: Use architectural patterns for reorganizing Alan's sidecar management. Vision capability can be added later.

**Estimated Effort**: 1-2 weeks for pattern analysis + sidecar reorganization.

---

## 4. Understand-Anything (C:\work\Understand-Anything)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 7/10 | Knowledge graph could enhance Alan's memory/reasoning |
| **Integration Complexity** | 3/5 | Knowledge graph integration; embedding pipeline |
| **Implementation Value** | 7/10 | Semantic memory retrieval; cross-session learning |
| **Maturity** | Production-ready | Knowledge graph with node/edge extraction, semantic analysis |
| **Primary Benefit** | Vector memory; semantic search; domain analysis | Improves long-term memory and context retention |

**Integration Path**: Replace/add vector memory backend. Use Understand-Anything's knowledge graph for semantic memory retrieval instead of/c in addition to current json_store/local_store.

**Estimated Effort**: 2-3 weeks — integrate knowledge graph, update memory provider, update orchestrator to use semantic search.

---

## 5. deepseek-harness (C:\work\deepseek-harness)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 5/10 | Agent orchestration patterns; persistent execution |
| **Integration Complexity** | 4/5 | Agent harness patterns; would require significant rearch |
| **Implementation Value** | 5/10 | Persistent task execution; queue management ideas |
| **Maturity** | Developer-facing | Harness for managing agent clusters, not end-user assistant |
| **Primary Benefit** | Persistent execution; agent clustering; queue management | Inform Alan's scheduler and approval queue design |

**Integration Path**: Borrow patterns for Alan's approval queue and scheduler. Not direct integration; conceptual borrowing.

**Estimated Effort**: 1 week — pattern analysis; no direct code integration needed.

---

## 6. agent-browser-workspace (C:\work\agent-browser-workspace)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 5/10 | Browser sidecar patterns = Alan's whisper-flow model |
| **Integration Complexity** | 3/5 | Protocol design; sidecar HMR patterns |
| **Implementation Value** | 5/10 | Refines Alan's existing sidecar approach; browser automation |
| **Maturity** | Early-stage | Browser automation, not production-ready for voice |
| **Primary Benefit** | Sidecar protocol design; HMR for sidecars | Refine Alan's voice sidecar protocol and developer workflow |

**Integration Path**: Use protocol design patterns for Alan's voice/TTS sidecars. Refine push-to-talk and TTS server communication.

**Estimated Effort**: 1 week — protocol analysis; incremental improvements.

---

## 7. vibecoder (C:\work\vibecoder)

| Metric | Score | Notes |
|--------|-------|-------|
| **Relevance** | 4/10 | AI coding assistant patterns; some prompt management |
| **Integration Complexity** | 3/5 | Prompt patterns; not directly relevant to voice |
| **Implementation Value** | 4/10 | Prompt management ideas; minor UI patterns |
| **Maturity** | Developer tool | Coding-focused, not assistant-focused |
| **Primary Benefit** | Prompt management; issue tracking patterns | Minor UI/UX improvements |

**Integration Path**: Borrow prompt formatting and issue-tracking patterns. Low value for core voice capabilities.

**Estimated Effort**: 2-3 days — low-value pattern borrowing.

---

## 9. Other repos (lower priority)

| Repo | Relevance | Notes |
|------|-----------|-------|
| **9router** (C:\work\9router) | 2/10 | AI routing gateway; not relevant to personal assistant |
| **calculator-project** (C:\work\calculator-project) | 1/10 | Minimal; not relevant |
| **gsap-skills** (C:\work\gsap-skills) | 2/10 | Frontend animations; not relevant |
| **Ellix-Connect** (not found as separate dir) | — | — |
| **Alan-research** (C:\work\Alan\alan-research) | 6/10 | Research notes; some relevant ideas |

---

## Priority Ranking

| Rank | Repository | Priority | Effort | Impact |
|------|-----------|----------|--------|--------|
| **1** | **VoiceStudio** | P0 — Critical | 2-3 weeks | Transformative: 100+ TTS, voice cloning, multilingual |
| **2** | **Qwen3-TTS** | P1 — High | 1 week | Drop-in TTS quality improvement |
| **3** | **Understand-Anything** | P1 — High | 2-3 weeks | Semantic memory enhancement |
| **4** | **agent-vision-toolkit** | P2 — Medium | 1-2 weeks | Sidecar patterns; vision later |
| **5** | **deepseek-harness** | P2 — Medium | 1 week | Pattern borrowing for scheduler/queue |
| **6** | **agent-browser-workspace** | P2 — Medium | 1 week | Sidecar protocol refinement |
| **7** | **vibecoder** | P3 — Low | 2-3 days | Minor prompt/UI patterns |
| **8** | **Other repos** | P3 — Low | Varies | Minimal or no value |

---

## Recommendation Summary

### Immediate (Phase 1 - 4 weeks)
1. **Integrate VoiceStudio MCP server** as Alan's TTS/ASR backend
   - Gains: 100+ TTS engines, voice cloning, 646-language dubbing
   - Keep Piper as lightweight fallback
   - Permission gate controls engine selection

2. **Add vector memory backend** using Understand-Anything patterns
   - Gains: Semantic memory retrieval; better long-term context
   - Replaces need for separate cognee/mem0 optional deps

3. **Refine sidecar management** using agent-vision-toolkit patterns
   - Gains: Better sidecar lifecycle management; health checks
   - Foundation for future capabilities

### short-term (Phase 2 - 8 weeks)
4. **Integrate Qwen3-TTS** as optional engine
   - Gain: Better TTS quality at Piper's size
   - Optionally replace Piper entirely

5. **Enhance planner with LLM assistance**
   - Gain: Better handling of complex, non-routine requests

### Mid-term (Phase 3 - 12 weeks)
6. **Add vision/LLM multimodal capability**
   - Gain: Screen understanding; image analysis

7. **Formal plugin system**
   - Gain: Third-party capability extension

### Optional (Future)
8. **Real-time voice pipeline**
   - Gain: Low-latency conversation

9. **Agent persistence across sessions**
   - Gain: Agent memory survives session boundaries