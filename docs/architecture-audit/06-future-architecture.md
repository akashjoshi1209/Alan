# Alan — Future Architecture Proposal

## Capability Domains

### 1. Intelligence — Reasoning, LLMs and Model Routing

**Current**: HeuristicPlanner + ModelRouter with provider failover.

**Proposed Architecture**:

```
User Request → Trace → Memory Retrieval → (Prior Lessons) → Planner →
  │                                                       │
  └──→ Capability Selection ──→ Permission Gate ──→ Execution ──→ Observation
                                                                │
                                                             → Memory Decision ──→ Response
                                                                     (store important)
```

**Key Interfaces**:
- `ModelRouter` — select model, failover between providers
- `PermissionGate` — check risk level, user approval
- `Planner` — heuristic or LLM-generated plans
- `CapabilityHandler` — map plan action → tool name

**New Additions**:
- `LLMSelector` — dynamic provider selection based on cost, capability, availability
- `PlanValidator` — validate plan before execution (prevent impossible steps)
- `CapabilityRegistry` — formal registry of all capabilities (beyond current tool registry)

**Data Flow**:
1. User request → trace_event("request_received")
2. Memory retrieval → fetch relevant lessons/MemoryItems
3. Planner generates steps → trace_event("plan_generated")
4. Each step checked by gate → trace_event("gate_check") [success/denied]
5. Capability executes → trace_event("capability_start") → ... → trace_event("capability_end")
6. Observation stored (if passes relevance) → trace_event("memory_store")
7. Response generated via router → trace_event("response_generated")

---

### 2. Communication — Speech, TTS, ASR and Multilingual Support

**Current**: Sidecar-based whisper-flow (ASR) + Piper/TTS sidecar (TTS).

**Proposed Architecture**:

```
┌─────────────────────────────────────────────────────────────────┐
│                        Communication Layer                       │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────────────┐    │
│  │  ASR Engine  │  │  TTS Engine  │  │  Translation Unit   │    │
│  │ (whisper-flow│  │ (Piper/OmniV │  │ (VoiceStudio MCP)   │    │
│   │, Kokoro, ..)│  │ oice, Qwen3) │  │                     │    │
│  └─────────────┘  └─────────────┘  └─────────────────────┘    │
│          │               │                │                  │     │
│  User ↔  │               │                │                  │     │
│  Voice ↔ │               │                │                  │     │
└──────────┴─────────────┴─────────────────────────────────────────┘
```

**Standardized Interfaces**:
- `SpeechEngine` — abstract base for all ASR/TTS engines
- `VoiceProfile` — cloned/reference voice management
- `MultilingualSupport` — language selection for TTS/ASR
- `EngineCapability` — what each engine supports (languages, features)

**Engine Abstraction**:
```
abstract class SpeechEngine:
    async transcribe(audio_stream) → Text
    synthesize(text, voice_profile=None) → audio_stream
    get_capabilities() → EngineCapabilities
    get_language(lang_code) → bool
```

**Engine Registries**:
- `BuiltInEngines`: Piper (CPU, default), Qwen3-TTS (CPU, higher quality)
- `MCPBackends`: VoiceStudio, OpenAI TTS, ElevenLabs (optional, opt-in)
- `FallbackChain`: Piper → Qwen3 → VoiceStudio engine → system default

**New Additions**:
- `VoiceProfileManager` — create, save, load voice clones
- `LanguageRouter` — select language for TTS/ASR
- `EngineFallback` — automatic fallback on engine failure
- `AudioNormalizer` — pre/post processing for consistent output

**Data Flow (TTS example)**:
1. `say(text, voice="clone_123", language="en")` →
2. Permission gate checks voice clone approval →
3. Engine selector chooses based on user default + capabilities →
4. Engine synthesizes → audio → play → 
5. Observe duration/quality → store lesson if notable

---

### 3. Perception — Vision, Screen and Image Understanding

**Current**: Not implemented (browser sidecar exists but not fully realized).

**Proposed Architecture**:

```
┌─────────────────────────────────────────────────────────────────┐
│                      Perception Layer                            │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────┐  ┌───────────────────────┐  ┌────────────┐ │
│  │ Screen Γrab │  │  Image/Video Analysis │  │  LLM Vision│ │
│  │ (PIL, MSS)   │  │ (local multimodal LLM)  │  │ (Ollama)   │ │
│  └─────────────┘  └───────────────────────┘  └────────────┘ │
│          │               │                     │              │
│  User ↔  │               │                     │              │
│  Screen  ◄──────────────┘                     │              │
└──────────►  Request: "What's on this screen?" │              │
                                           │              │
                               ┌────────────────┘              │
                               │  Vision Result: "Chrome is open│
                               │  Text editor with Python file" │
                               └──────────────────────────────────┘
```

**Standardized Interfaces**:
- `VisionCapability` — what perception tasks Alan can perform
- `ImageDescriptor` — text description of image/content
- `ScreenQuery` — user query about current screen
- `VisionProvider` — abstract base for vision engines

**Vision Providers**:
1. **Local multimodal LLM** (Ollama + LLaVA, ConnectingGPT, etc.)
   - runs locally, no API keys
   - moderate quality, ~2-5s per query
2. **Cloud vision** (optional, opt-in)
   - higher quality, faster
   - requires user consent and API keys
3. **Browser DOM inspection** (for web contexts)
   - exact element tree, not pixel-based
   - web-specific

**New Interfaces**:
- `ask_about_screen(query)` → "What text is in this window?"
- `describe_current_screen()` → natural language description
- `find_element_text(element_path)` → "Submit button, blue, disabled"

**Data Flow**:
1. User asks "What's on my screen?" →
2. Permission gate (privacy-sensitive!) → user approval
3. Screen capture → image preprocessing →
4. Vision provider processes → natural language result →
5. Result stored in memory (if relevant) →
6. Response included in next chat turn

---

### 4. Memory — Persistent Memory, Retrieval and Knowledge Graphs

**Current**: json_store (session), local_store (long-term), cognee/mem0 (optional), relevance scoring.

**Proposed Architecture**:

```
┌─────────────────────────────────────────────────────────────────┐
│                         Memory Layer                               │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────┐  ┌───────────────────────┐  ┌────────────┐ │
│  │ Short-term ◄──│  │  Long-term Semantic       │ │ Knowledge   │ │
│  │ (session)     │  │  Memory (vector store)   │ │ Graph (KG)  │ │
│  │ (JSON, transient)│  │ (sentence-transformers) │ │ (Understand-│ │
│  └─────────────┘  │  │                        │ │ anything) │ │
│          │         │  │  └──────────────────────┘  │             │ │
│          │         │  │                       │              │ │
│          │         │  │                       │              │ │
│  User ↔  │         │  │                       │              │ │
│  Request ──►│         │  │                       │              │ │
│          │         │  │                       │              │ │
│          │         │  │                       │              │ │
└──────────►                                       │              │
                                              │              │
                               ┌────────────────────────────────────┘ │
                               │  Memory Retrieval Pipeline          │
                               │  1. Keyword match (fast)            │ │
                               │  2. Vector similarity (semantic)    │ │
                               │  3. Knowledge graph traversal       │ │
                               │  4. Importance re-ranking           │ │
                               │  5. Return top-k relevant items     │ │
                               └───────────────────────────────────────┘
```

**Storage Tiers**:
1. **Session Memory** (JSON in SESSION_DIR) — transient, per-conversation
2. **Long-term Episodic** (SQLite/JSON in DATA_DIR) — persisted across sessions
3. **Semantic Memory** (vector store) — similarity-based retrieval
4. **Knowledge Graph** (Understand-Anything) — structured domain knowledge

**Retrieval Pipeline** (ranked by speed/cost):
1. **Keyword match** — fast, exact string matching on metadata
2. **Vector similarity** — sentence-transformers embeddings, top-k cosine similarity
3. **Knowledge graph traversal** — hop through related concepts
4. **Lesson relevance** — importance bar from lessons system

**New Interfaces**:
- `store_memory(item, level=MemoryLevel.EPISODIC, importance=0.5)` — with importance scoring
- `retrieve_memories(query, k=5, filters={})` — retrieve top-k relevant
- `forget_memory(item_id)` — remove specific memory
- `get_memory_stats()` — usage, size, retrieval rate

**Knowledge Graph Integration** (Using Understand-Anything):
- Extract entities/concepts from chat context
- Store as directed graph: Concept A → "related to" → Concept B
- Traverse graph for cross-session context
- Surface "prior lessons" for recurring topics

**Data Flow (memory retrieval example)**:
1. New chat turn begins →
2. `retrieve_memories(query="previous discussion about travel")` →
3. Pipeline runs: keyword → vector → graph traversal →
4. Return top-3 relevant memories with importance scores →
5. Planner incorporates memories into context →
6. Model generates response with retrieved context →
7. Important observations gatekept for long-term storage

---

### 5. Execution — Tools, Browser Automation and Computer Control

**Current**: Tool registry (browser, coding, execution, knowledge, music, vibecoder, schedule, internet).

**Proposed Architecture**:

```
┌─────────────────────────────────────────────────────────────────┐
│                       Execution Layer                              │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────────────┐  ┌───────────────────────┐  ┌───────┐ │
│  │  Tool Registry      │  │  Agent Framework        │  │  OS     │ │
│  │ (registered tools)  │  │ (planning+agent loops)│  │ Controls│ │
│  └─────────────────────┘  └───────────────────────┘  └───────┘ │
│          │                   │                   │             │ │
│  Plan →  │                   │                   │             │ │
│  Step →  │                   │                   │             │ │
│  │       │                   │                   │             │ │
│  ▼       ▼                   ▼                   ▼             │ │
│  Tool    Agent               Computer            │             │ │
│  Invoke  Run                   Control            │             │ │
└────────────►──────────────►───────────────────────┘             │ │
                                                                     │ │
                                                        ────────────────┘ │
                                                                         │
                                                              User Approval │
                                                                     │
                                                                            ┌────┘
                                                                   Permission Gate
```

**Tool Abstraction**:
```
abstract class Tool:
    def get_capability() → str:  # e.g. "code.edit", "web.search"
    def get_risk_level() → RiskLevel:  # low, medium, high, critical
    def execute(context, params) → Result:
    def validate_params(params) → bool | str:  # validation
```

**Agent Framework** (new):
- `Agent` — base class for capability agents
- `AgentContext` — runtime state (memory, permission gate, model router)
- `AgentResult` — standardized success/failure with reason
- `AgentPlanner` — decide which agent/tool for each plan step

**New Tools**:
- `ComputerControl` — high-level OS operations (window management, file ops)
- `WebAutomation` — enhanced browser control (fill forms, click, extract)
- `CodeEditor` — structured code edit (refactor, not just text replace)
- `DataIngestion` — import data from CSV, JSON, SQL, etc.

**Permission Escalation**:
- Each tool has `risk_level` (low/medium/high/critical)
- Low: auto-execute (e.g., file read, web search)
- Medium: background approval (once per session)
- High/critical: explicit per-request approval
- `AgentResult(success=False)` if denied

**Data Flow (code edit example)**:
1. Plan step: "edit line 42 to fix the bug" →
2. Tool registry maps → `code.edit` →
3. Risk check: "code edit" = medium risk →
4. Permission gate: first edit of session requires approval →
5. User approves (or denies) →
6. Tool executes with sandbox restrictions →
7. Result stored as observation →
8. Lesson learned if error occurred

---

### 6. Autonomy — Planning, Task Management and Long-Running Execution

**Current**: HeuristicPlanner + Scheduler + ApprovalQueue. Each `ask()` is single-turn.

**Proposed Architecture**:

```
┌─────────────────────────────────────────────────────────────────┐
│                       Autonomy Layer                               │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────────────┐  ┌───────────────────────┐  ┌───────┐ │
│  │  Task Planner       │  │  Approval Queue         │  │  Scheduler│ │
│  │ (multi-turn, goal- │  │ (per-capability approval│  │ (cron-like)│ │
│   │   directed)       │   │   + cumulative setup)  │  │           │ │
│  └─────────────────────┘  └───────────────────────┘  └───────┘ │
│          │                   │                   │             │ │
│  Goal →  │                   │                   │             │ │
│  │       │                   │                   │             │ │
│  ▼       ▼                   ▼                   ▼             │ │
│  Plan →   │──────────────────│──────────────────│────────► │ │
│  │        │  ongoing       │  per-step        │  scheduled │ │
│  ▼        ▼                 │  approvals       │  tasks       │ │
│  Execute ──────────────────►──────────────────►──────────────│ │
│                                        │                    │ │
│                              Long-running  │              ││
│                              task support  │              ││
│                                             │              ││
│                                    ┌───────────────┘ ││
│                                    │  Task State   │ ││
│                                    │ (running/paused│││
│                                    │  /completed)  │││
│                                    └───────────────┘ ││
│                                             │         ││
│                                      ✓  ✗       │││
│                                      ✓  ✗       │││
│                                             │         ││
│                                    ✓ Task ✓  ✗ Task  │││
│                                    │  completion   │││
│                                    │  callback     │││
│                                    └───────────────┘││
│                                             │         ││
│                                              ✓         ││
│                                               │         ││
│                                    ✓✓✓  Long-running  ✓✓✓ task    ││
│                                    ✓✓✓  task with   ✓✓✓  subtasks     ││
│                                    ✓✓✓  subtasks      ✓✓✓  subtasks   ││
│                                             │         ││
│                                    ✓✓✓  Nested tasks   ✓✓✓  nested tasks ││
│                                             │         ││
│                                              ✓         ││
│                                               │         ││
│                                    ✓✓✓  Recurring     ✓✓✓  recurring task     ││
│                                    ✓✓✓  tasks          ✓✓✓  tasks              ││
│                                             │         ││
│                                               │         ││
│                                    ✓✓✓  Daemon tasks     ✓✓✓  daemon tasks       ││
│                                             │         ││
│                                              ✓         ││
│                                               │         ││
│                                    ✓✓✓  Service tasks    ✓✓✓  service tasks      ││
│                                             │         ││
│                                              ✓         ││
│                                               │         ││
│                                    ✓✓✓  Daemon tasks     ✓✓✓  daemon tasks       ││
│                                             │         ││
│                                              ✓         ││
│                                               │         ││
│                                    ✓✓✓  Daemon tasks     ✓✓✓  daemon tasks       ││
│                                             │         ││
│                                               │         ││
│                                    ✓✓✓  Daemon tasks     ✓✓✓  daemon tasks       ││
│                                             │         ││
╘═══════════════════════════════════════════════════════════════════════

```

**Task States**:
- `pending` — queued, not started
- `running` — in progress
- `paused` — user paused
- `completed` — finished successfully
- `failed` — error occurred
- `cancelled` — user cancelled

**New Interfaces**:
- `start_task(goal, on_complete callback)` — begin multi-turn task
- `pause_task()` — pause current task
- `resume_task()` — resume paused task
- `get_task_status()` — current state, progress
- `cancel_task()` — cancel current task

**Data Flow (long-running task example)**:
1. User: "Analyze this repo and create a summary" →
2. `start_task(goal="analyze repo and create summary")` →
3. Planner breaks into steps: "clone repo", "run scripts", "analyze results", "write summary" →
4. Each step goes through permission gate →
5. Track progress: "completed 2/4 steps" →
6. User can `pause_task()` or `cancel_task()` at any point →
7. On completion: `on_complete(callback)` with summary →
8. Summary stored in long-term memory →

---

### 7. Extensibility — Plugins, MCP and External Services

**Current**: Tool registry with ~15 tools. No formal plugin system.

**Proposed Architecture**:

```
┌─────────────────────────────────────────────────────────────────┐
│                    Extensibility Layer                            │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────────────┐  ┌───────────────────────┐  ┌────────┐ │
│  │  Plugin Registry    │  │  MCP Integration        │  │  External│ │
│  │ (discover + load)   │  │ (VoiceStudio, OpenAI) │  │  Services│ │
│  └─────────────────────┘  └───────────────────────┘  └────────┘ │
│          │                   │                   │              │ │
│  Load →   │                   │                   │              │ │
│  │        │                   │                   │              │ │
│  ▼        ▼                   ▼                   ▼              │ │
│  Register │──────────────────►──────────────────│◄───────────────│ │
│  │         │  dynamic       │  runtime         │  opt-in      │ │
│  ▼         ▼                 │  registration    │  only        │ │
│  Enable   │                 │                  │              │ │
│  │        │                 │                  │              │ │
│  ▼        ▼                 ▼                  │              │ │
│  Use      │──────────────────►──────────────────┘              │ │
│  │         │  on-demand      │  available          │              │ │
│  ▼         ▼                 │                       │              │ │
│  Invoke   │                   │                       │              │ │
│  │        │                   │                       │              │ │
│  ▼        ▼                   ▼                       │              │ │
│  Capability   Capability    Capability               │              │ │
│  Handler     Handler      Handler                  │              │ │
│                                             │              │ │
│                            ═══════════════════════════════════ │ │
│                         Plugin Lifecycle:                          │ │
│                                                                     │ │
│  1. Discover: filesystem scan, package.json, entry points           │ │
│  2. Validate: check compatibility, risk level, dependencies        │ │
│  3. Load: import module, register capabilities                    │ │
│  4. Enable: add to tool registry, update UI                       │ │
│  5. Use: invoke through normal Alan pipeline                      │ │
│  6. Disable: remove from registry, clean up                     │ │
│  7. Unload: unimport module, garbage collect                      │ │
│                                                                     │ │
│  Plugin Entry Point:                                                  │ │
│    class AlanPlugin:                                                  │ │
│    │ name: str                                                         │ │
│    │ version: str                                                      │ │
│    │ capabilities: List[str]  # mapped to tool names                │ │
│    │ risk_level: RiskLevel              # default for all caps       │ │
│    │ initialize(context: AlanRuntime) → None                       │ │
│    │ cleanup() → None                                                 │ │
│                                                                     │ │
╘══════════════════════════════════════════════════════════════════════
```

**Plugin Discovery**:
1. Scan `~/.alan/plugins/` directory
2. Scan `alan/plugins/` relative to ALAN_HOME
3. Read `plugin.json` from each plugin dir:
   ```json
   {
     "name": "my-plugin",
     "version": "0.1.0",
     "capabilities": ["code.refactor", "git.commit"],
     "risk_level": "medium",
     "entry": "plugin.py"
   }
   ```
4. Auto-register capabilities → tool mappings
5. Add to UI (settings → plugins)

**MCP Integration** (VoiceStudio example):
1. VoiceStudio runs as MCP sidecar on localhost:port
2. Alan sends MCP request: `{"capability": "tts", "text": "hello", "voice": "clone_123"}`
3. VoiceStudio responds: `{"success": true, "audio_url": "...}"`
4. Alan plays audio, stores observation

**External Service Opt-in**:
- Each external service (OpenAI TTS, ElevenLabs, etc.) is opt-in
- User explicitly adds API keys via settings
- Service appears in engine selector as available option
- Usage tracked; user can revoke access

**New Interfaces**:
- `PluginManager` — discover, load, enable, disable plugins
- `MCPClient` — standardized MCP request/response
- `ExternalService` — abstract base for opt-in services (TTS, STT, translation)
- `ServiceRegistry` — register available external services

**Data Flow (plugin example)**:
1. User installs plugin → drops in `~/.alan/plugins/my-plugin/`
2. Alan scans on startup → discovers `plugin.json` →
3. Loads module → calls `plugin.initialize(alan_runtime)` →
4. Plugin registers capabilities → tool registry updated →
5. User can now say "Alan, use my plugin to do X" →
6. Tool routes to plugin's implementation →
7. On uninstall: remove dir, Alan refreshes on next start

---

## Component Relationships Diagram

```
┌─────────────────────────────────────────────────────────────────┐
│                        Alan Runtime                              │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  Settings  →  EventBus  →  PermissionGate  →  ModelRouter       │
│           │              │              │              │        │
│           ▼              ▼              ▼              ▼        │
│      KnowledgeStore   │      ToolRegistry     │   Planner   │
│           │              │              │              │        │
│           ▼              ▼              ▼              ▼        │
│      MemoryObserver   │      CapabilityHandler│   Steps     │
│           │              │              │              │        │
│           ▼              ▼              ▼              ▼        │
│      Long-term Memory ◄──┸──►──►──►──►──►──►──►──►──►──►──►──►──► │
│                              (lessons, observations)           │
│                                                                   │
│   ┌─────────────────────┐  ┌─────────────────────────────────┐ │
│   │   Vision Layer      │  │   Communication Layer            │ │
│   │ (screen capture →   │  │  (ASR ↔ TTS ↔ translation)         │ │
│   │   vision LLM)       │  │  (sidecar engines + MCP)           │ │
│   └─────────────────────┘  └─────────────────────────────────┘ │
│                                                                   │
│   ┌─────────────────────┐  ┌─────────────────────────────────┐ │
│   │   Autonomy Layer    │  │   Extensibility Layer             │ │
│   │ (multi-task,       │  │  (plugins, MCP, external services)│ │
│    │  long-running)    │  │                                   │ │
│   └─────────────────────┘  └─────────────────────────────────┘ │
└─────────────────────────────────────────────────────────────────┘
```

## Data Flow Summary: Full Request Lifecycle

```
1. User Input (voice or text)
   │
   ▼
2. trace_event("input_received")
   │
   ▼
3. Memory Retrieval Pipeline
   │   • Keyword match (fast)
   │   • Vector similarity (semantic)
   │   • Knowledge graph traversal
   │   • Return top-k relevant items with importance scores
   │
   ▼
4. Permission Gate Check
   │   • For each capability in plan:
   │   • Risk level assessment
   │   • User approval (first time per capability type)
   │   • Denial → degrade plan (skip capability)
   │
   ▼
5. Planner Generates Steps
   │   • Heuristic or LLM-assisted
   │   • Each step maps to capability → tool
   │   • Dependencies between steps noted
   │
   ▼
6. Capability Execution (iterative)
   │   • For each step:
   │   • ToolRegistry.lookup(capability) → tool
   │   • Tool.execute(context, params)
   │   • Sandbox/restriction based on risk level
   │   • Observation captured
   │
   ▼
7. Observation & Memory Decision
   │   • What worked? what failed?
   │   • Importance scoring (relevance.py)
   │   • Store if above threshold → long-term memory
   │   • Lessons recorded for recovery
   │
   ▼
8. Response Generation
   │   • ModelRouter selects model
   │   • Context includes retrieved memories
   │   • Stream or complete response
   │
   ▼
9. (Optional) Voice Output
   │   • say(text) → permission gate → engine selector → TTS sidecar → audio
   │   • Pipeline: text → engine → audio → play → observe duration/quality
   │
   ▼
10. Session ends → memories persisted based importance scoring
```

## Interface Specification Summary

| Domain | Interface | Parameters | Returns | Risk Level |
|--------|-----------|------------|---------|------------|
| **say** | `speak(text, voice=None, language="en")` | text, optional voice profile, language | audio playback | low (decoration, not core) |
| **listen** | `listen(timeout=None, language="en")` | timeout, language | transcript text | medium (audio capture) |
| **search_web** | `search(query, max_results=5)` | query, result limit | list of results | low |
| **open_target** | `open(url)` | URL | navigation result | low |
| **code_edit** | `edit(code_diff)` | diff string | edited code | medium |
| **code_analyze** | `analyze_repo(path)` | repo path | analysis report | medium |
| **voice_clone** | `clone_voice(audio_sample, name)` | audio, name | voice profile ID | high (new voice creation) |
| **screen_query** | `query_screen(natural_language)` | query | description or "nothing relevant" | medium (privacy) |
| **start_task** | `start_task(goal, on_complete)` | goal callback | task_id, status | medium (long-running) |
| **plugin_load** | `load_plugin(path)` | plugin directory path | success/failure | medium (dynamic code) |
| **mcp_request** | `mcp_request(capability, params)` | capability name, params | result from backend | varies (depends on backend) |

## Lifecycle Management

### Capability Lifecycle
1. **Register** — added to tool registry (built-in or plugin)
2. **Map** — capability name → tool name (in `_CAPABILITY_HANDLERS`)
3. **Expose** — added to UI (settings → capabilities)
4. **Approve** — permission gate checks risk, user approval if needed
5. **Execute** — tool runs with appropriate sandboxing
6. **Observe** — result captured as observation
7. **Learn** — lessons recorded if notable success/failure
8. **Forget** — above threshold, persists; below, transient

### Engine Lifecycle (TTS/ASR)
1. **Discover** — scan available engines (Piper default, others optional)
2. **Select** — user choice or default based on hardware
3. **Initialize** — load model, warm up, check GPU/CPU availability
4. **Use** — synthesize/transcribe per request
5. **Monitor** — health checks, memory usage, latency
6. **Fallback** — if engine fails, try next in chain
7. **Cleanup** — unload model, free memory on shutdown

### Plugin Lifecycle
1. **Discover** — scan plugin directories on startup
2. **Validate** — check plugin.json, compatibility, risk level
3. **Load** — import module, call initialize()
4. **Register** — add capabilities to tool registry
5. **Enable** — capabilities now available in Alan
6. **Use** — invoke through normal Alan pipeline
7. **Disable** — remove from registry, keep module loaded
8. **Unload** — call cleanup(), unimport module, garbage collect

### Memory Lifecycle
1. **Capture** — every capability observation recorded to event bus
2. **Score** — relevance.py determines importance (0.0-1.0)
3. **Threshold** — above threshold → long-term memory; below → transient
4. **Store** — session JSON + long-term DATA_DIR persistence
5. **Retrieve** — pipeline: keyword → vector → graph → rerank
6. **Forget** — automatic trimming (configurable TTL), user-initiated cleanup
7. **Audit** — memory stats, retrieval rate, storage size visible in settings

## Error Recovery Patterns

### Capability Failure
1. Tool returns `AgentResult(success=False, reason="...")`
2. Plan step marked as failed
3. Lessons recorded: "code_edit failed on repo X because Y"
4. Next attempt at same task starts where last one stopped
5. User notified: "I tried editing the code but encountered an error. Learn from this? [Yes] [No]"

### Engine Failure (TTS/ASR)
1. Engine sidecar crashes or timeout
2. Fallback to next engine in chain
3. User notified: "Piper TTS unavailable, switched to OmniVoice"
4. Observation stored: "TTS fallback triggered"
5. Lesson: "engine X unstable; prefer Y for future"

### Permission Denial
1. Gate denies capability with reason
2. Plan step degraded (skipped, replaced with fallback)
3. User notified inline: "I couldn't [action] because of permissions. Use settings to adjust."
4. Option to "Adjust permissions" opens settings panel
5. Chat turn continues with degraded plan

### Memory Corruption / Error
1. Memory store write fails → error logged, not propagated
2. Read returns partial data → graceful degradation (some memories lost)
3. Rebuild from last known good state on next startup
4. User notified only if critical memory lost

## Testing Requirements

### Unit Tests
- Each tool's `execute()` function with happy path + error cases
- Permission gate: deny/allow for each risk level
- Model router: failover between providers
- Memory relevance scoring with known test data

### Integration Tests
- End-to-end `ask()` with full pipeline
- Voice input → planner → tool execution → response cycle
- Multi-turn conversation with memory retrieval
- Sidecar startup/health check + recovery

### Permission Tests
- Each capability tested with: auto-approve, first-time approval, denial
- Per-capability approval tracking (not global)
- Settings panel: add/remove permissions

### Sidecar Tests
- Whisper-flow sidecar startup and health check
- TTS sidecar engine selection and fallback
- Protocol version compatibility checks

### Performance Tests
- Memory retrieval latency < 500ms with 1000+ items
- TTS inference time per engine (Piper ~2s, OmniVoice ~5s, Qwen3 ~3s)
- Sidecar startup latency < 3s

### Security Tests
- Permission gate denies all high/critical risk actions without approval
- No secrets or API keys in logs (JSONL trace redaction)
- Sidecar processes cannot access main process memory
- Plugin sandboxing prevents unauthorized file access

## Measurable Completion Criteria

### Phase 1 (4 weeks) — Foundation
- [ ] Vector memory backend integrated (Understand-Anything patterns)
- [ ] Permission gate enhanced with per-capability tracking
- [ ] Sidecar health checks added (whisper-flow, TTS)
- [ ] Memory relevance scoring verified with test data
- [ ] All existing tests pass (597+ tests)

### Phase 2 (8 weeks) — Communication & Autonomy
- [ ] VoiceStudio MCP integration (TTS backend)
- [ ] Qwen3-TTS as optional engine
- [ ] Multi-task support: `start_task()` / `pause_task()` / `resume_task()`
- [ ] Long-running task persistence across sessions
- [ ] All voice capabilities work (Piper + VoiceStudio + Qwen3)

### Phase 3 (12 weeks) — Perception & Extensibility
- [ ] Vision/LLM multimodal capability (screen query)
- [ ] Plugin system: discover + load + enable + disable
- [ ] External service opt-in framework (OpenAI TTS, etc.)
- [ ] Knowledge graph traversal for memory retrieval
- [ ] Full audit: all 7 deliverables complete

### Phase 4 (Ongoing) — Polish & Scale
- [ ] Performance benchmarks met (memory retrieval, TTS inference)
- [ ] Security audit passed (no secrets in logs, proper sandboxing)
- [ ] Cross-platform: Windows, macOS, Linux all functional
- [ ] Documentation complete (all 7 deliverables + user guides)
- [ ] beta release with core new capabilities