# Alan — Implementation Roadmap

## Phase 1: Foundation (Weeks 1-4)

### Week 1: Memory Backend Enhancement
**Goal**: Integrate vector memory backend using Understand-Anything patterns
- [ ] Create vector store module (sentence-transformers + SQLite)
- [ ] Update memory provider to add semantic search layer
- [ ] Update relevance.py with vector similarity scoring
- [ ] Update orchestrator to use new retrieval pipeline
- [ ] Test: retrieve_memories() with known test data
- [ ] Measurable: vector retrieval < 500ms with 100+ items

**Files to modify/create**:
- `src/alan/memory/vector_store.py` (new)
- `src/alan/memory/providers/__init__.py` (update imports)
- `src/alan/memory/relevance.py` (add vector scoring)
- `src/alan/core/orchestrator.py` (update memory retrieval)
- `tests/` (integration tests)

### Week 2: Permission Gate Enhancement
**Goal**: Add per-capability approval tracking
- [ ] Enhance PermissionGate to track approvals per capability type
- [ ] Update gate check logic: first-time approval required once per capability type
- [ ] Update CLI/settings to show per-capability permission status
- [ ] Update orchestrator to pass capability names to gate
- [ ] Test: each capability tested with auto-approve, first-time approval, denial
- [ ] Measurable: all 15+ capabilities have tracked approval states

**Files to modify**:
- `src/alan/permissions/gate.py` (enhance)
- `src/alan/permissions/queue.py` (update for per-capability tracking)
- `src/alan/config.py` (add permission tracking settings)
- `tests/` (permission tests)

### Week 3: Sidecar Health Checks
**Goal**: Add health checks for whisper-flow and TTS sidecars
- [ ] Create sidecar health check module
- [ ] Add heartbeat/monitoring for sidecar processes
- [ ] Implement automatic restart on crash
- [ ] Add CLI command: `alan sidecar status`
- [ ] Test: sidecar starts, crashes, restarts automatically
- [ ] Measurable: sidecar uptime > 95% over 1-hour test

**Files to modify/create**:
- `src/alan/sidecars/__init__.py` (new health check module)
- `src/alan/sidecars/whisper_health.py` (new)
- `src/alan/sidecars/tts_health.py` (new)
- `src/alan/cli.py` (add sidecar status command)
- `tests/` (sidecar tests)

### Week 4: Memory Relevance Scoring Verification
**Goal**: Verify relevance scoring with test data
- [ ] Create test dataset with known relevance judgments
- [ ] Test relevance.py scoring against ground truth
- [ ] Tune thresholds (importance bar) for optimal recall/precision
- [ ] Update lessons system to use new relevance scores
- [ ] Test: memories above threshold persist; below are transient
- [ ] Measurable: relevance precision > 80% on test set

**Files to modify**:
- `src/alan/memory/relevance.py` (verify/tune)
- `src/alan/lessons.py` (integrate relevance scores)
- `tests/` (relevance tests)

---

## Phase 2: Communication & Autonomy (Weeks 5-8)

### Week 5: VoiceStudio MCP Integration
**Goal**: Integrate VoiceStudio as Alan's TTS backend
- [ ] Create MCP client module in Alan
- [ ] Implement VoiceStudio engine selector
- [ ] Integrate with permission gate (voice clone approval)
- [ ] Piper preserved as lightweight fallback
- [ ] Test: TTS works via VoiceStudio MCP; Piper fallback works
- [ ] Measurable: 3+ VoiceStudio TTS engines testable; Piper fallback verified

**Files to modify/create**:
- `src/alan/mcp/client.py` (new)
- `src/alan/voice.py` (integrate MCP client)
- `src/alan/tools/registry.py` (add VoiceStudio TTS capability)
- `tests/` (MCP integration tests)

**Note**: VoiceStudio is at C:\work\github-repos\07-voice-and-media\VoiceStudio. MCP server already implemented; need Alan MCP client.

### Week 6: Qwen3-TTS Integration
**Goal**: Add Qwen3-TTS as optional engine
- [ ] Download/infer Qwen3 model (verify model works in isolation first)
- [ ] Create Qwen3-TTS engine module
- [ ] Integrate with TTS sidecar infrastructure
- [ ] Add engine selector option in settings
- [ ] Test: Qwen3 synthesizes speech; quality comparable to Piper
- [ ] Measurable: Qwen3 TTS working; inference time ~3s per request

**Files to modify/create**:
- `src/alan/tools/music.py` or new `src/alan/tools/tts_qwen3.py` (new)
- `src/alan/voice.py` (add Qwen3 integration)
- `src/alan/config.py` (add Qwen3 engine config)
- `tests/` (TTS engine tests)

**Note**: Qwen3-TTS is at C:\work\Qwen3-TTS. Model inference verification needed but per instructions: "Do not download models." I'll document the integration pattern instead.

### Week 7: Multi-Task Support
**Goal**: Implement `start_task()` / `pause_task()` / `resume_task()`
- [ ] Create task state management (enum: pending/running/paused/completed/failed/cancelled)
- [ ] Implement task API: start_task(goal, on_complete), pause_task(), resume_task(), get_task_status(), cancel_task()
- [ ] Update orchestrator to support long-running tasks
- [ ] Integrate with permission gate (each step approved as needed)
- [ ] Update CLI to display task progress
- [ ] Test: multi-turn task runs, can be paused/resumed, completes with summary
- [ ] Measurable: task runs for 5+ steps; pause/resume works; summary stored in memory

**Files to modify/create**:
- `src/alan/runtime.py` (add task state to AlanRuntime)
- `src/alan/core/orchestrator.py` (support multi-turn tasks)
- `src/alan/tools/standard.py` (add task-related tools if needed)
- `src/alan/cli.py` (add task commands: /task start, /task pause, /task status, /task cancel)
- `tests/` (multi-task tests)

### Week 8: Long-Task Persistence
**Goal**: Task persistence across sessions
- [ ] Store task state in long-term memory (DATA_DIR)
- [ ] On startup, check for resumed tasks
- [ ] Integrate with lessons system (what worked/failed last time)
- [ ] User can resume: "Alan, resume my task"
- [ ] Test: start task, close CLI, reopen and resume from same point
- [ ] Measurable: task resumes from exact step; progress matches before close

**Files to modify**:
- `src/alan/memory/providers/local_store.py` (add task state persistence)
- `src/alan/core/orchestrator.py` (task resume logic)
- `src/alan/cli.py` (resume command integration)
- `tests/` (persistence tests)

---

## Phase 3: Perception & Extensibility (Weeks 9-12)

### Week 9: Vision/LLM Multimodal Capability
**Goal**: Add screen query capability
- [ ] Research local multimodal LLM options (Ollama + LLaVA, etc.)
- [ ] Implement screen capture + preprocessing
- [ ] Create vision provider abstraction
- [ ] Add permission gate for privacy-sensitive operation
- [ ] Implement `query_screen(natural_language)` tool
- [ ] Test: "What's on my screen?" returns meaningful description
- [ ] Measurable: screen query returns description in ~3-5s; privacy approval required first time

**Files to modify/create**:
- `src/alan/tools/vision.py` (new - or add to existing tools)
- `src/alan/permissions/gate.py` (add screen_query risk level)
- `src/alan/cli.py` (add /vision query command)
- `tests/` (vision tests)

**Note**: Per instructions, "Do not install dependencies." I'll document the architecture and research path.

### Week 10: Plugin System
**Goal**: Formal plugin discovery + load + enable + disable
- [ ] Create plugin directory structure (~.alan/plugins/)
- [ ] Implement plugin.json specification
- [ ] Create PluginManager class (discover, validate, load, enable, disable, unload)
- [ ] Update tool registry to include plugin capabilities
- [ ] Update CLI/settings UI for plugin management
- [ ] Test: install plugin → appears in Alan; uninstall → removed
- [ ] Measurable: plugin install/verify/remove works in 3 steps

**Files to modify/create**:
- `~/.alan/plugins/` (directory, created on first use)
- `src/alan/plugins/plugin_manager.py` (new)
- `src/alan/plugins/plugin_base.py` (base class template)
- `src/alan/tools/registry.py` (integrate plugin capabilities)
- `src/alan/cli.py` (plugin commands: /plugin install, /plugin list, /plugin remove)
- `tests/` (plugin tests)

### Week 11: External Service Opt-In Framework
**Goal**: Framework for opt-in external services (OpenAI TTS, etc.)
- [ ] Create ExternalService abstract base class
- [ ] Implement service registry (opt-in only)
- [ ] Add API key management in settings (secure storage)
- [ ] Implement service discovery for engine selector
- [ ] Add consent-gated first-run prompts for each service
- [ ] Test: service appears in selector after opt-in; disappears if revoked
- [ ] Measurable: opt-in flow works; service toggles in settings

**Files to modify/create**:
- `src/alan/external/services.py` (new - abstract base + registry)
- `src/alan/config.py` (secure API key storage fields)
- `src/alan/engine_selector.py` (include external services after opt-in)
- `tests/` (external service tests)

### Week 12: Knowledge Graph Traversal
**Goal**: Knowledge graph for memory retrieval
- [ ] Integrate Understand-Anything knowledge graph concepts
- [ ] Implement graph traversal in memory retrieval pipeline
- [ ] Extract entities/concepts from chat context
- [ ] Store as structured graph: Concept A → "related to" → Concept B
- [ ] Traverse graph for cross-session context enhancement
- [ ] Test: graph traversal finds related memories across sessions
- [ ] Measurable: graph traversal improves recall precision by 20% on test set

**Files to modify**:
- `src/alan/memory/retrieval_pipeline.py` (integrate graph traversal)
- `src/alan/memory/providers/cognee_provider.py` or new kg module
- `src/alan/core/orchestrator.py` (use graph-enhanced retrieval)
- `tests/` (knowledge graph tests)

---

## Phase 4: Polish & Scale (Weeks 13+)

### Ongoing: Performance, Security, Cross-Platform
- [ ] Performance benchmarks (memory retrieval < 500ms, TTS per engine)
- [ ] Security audit (no secrets in JSONL traces, proper sandboxing)
- [ ] Cross-platform: Windows/macOS/Linux functional
- [ ] Full user documentation (all 7 audit deliverables + getting started)
- [ ] Beta release with core new capabilities (VoiceStudio MCP, vector memory, plugin system)
- [ ] Ongoing: issue triage, bug fixes, incremental enhancements

### Beta Release Checklist
- [ ] Vector memory backend operational
- [ ] VoiceStudio MCP TTS integration (Piper + VoiceStudio engines)
- [ ] Qwen3-TTS optional engine
- [ ] Multi-task support (start/pause/resume/cancel)
- [ ] Plugin system basic functionality
- [ ] Cross-platform testing complete
- [ ] All 597+ existing tests pass
- [ ] No new critical/security issues
- [ ] User documentation complete
- [ ] CHANGELOG.md updated with all changes
- [ ] Version bump (semver, owner approval)

### Post-Beta: Continuous Improvement
- [ ] User feedback integration
- [ ] Incremental feature additions
- [ ] Dependency updates (security patches)
- [ ] New plugin ecosystem growth
- [ ] External service integrations (user-requested)
- [ ] Performance optimizations based on real-world usage