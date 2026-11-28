# ALAN — AUTONOUS DESKTOP AGENT ASSESSMENT

## 1. Requirements Analysis — What Alan Already Satisfies

### 1.1 Core Intelligence Runtime ✅
- **Status**: Fully implemented
- **Evidence**: `src/alan/runtime.py` composition root; `src/alan/core/orchestrator.py` request pipeline; `src/alan/models/router.py` model routing with failover
- **Details**: Alan's main intelligence runtime is architected as a modular composition: Settings → EventBus → PermissionGate → Memory → Execution → Tools → ModelRouter → Orchestrator → AgentResult. The system deliberately owns no behavior of its own (assistant.py docstring). This is the foundation for autonomous operation.

### 1.2 Memory System ✅ (Partial — needs enhancement)
- **Status**: Session + long-term memory implemented; vector/ semantic memory missing
- **Evidence**: `src/alan/memory/providers/` (json_store, local_store); `src/alan/memory/relevance.py` importance scoring; `src/alan/lessons.py` learned from failures
- **Details**: Alan remembers important observations across sessions via relevance-scored persistence. Gap: no vector semantic memory by default (requires optional cognee/mem0 deps). For autonomous agent, needs vector retrieval for "recall previous task state" capability.

### 1.3 TTS (Text-to-Speech) ✅
- **Status**: Fully implemented; preserved per new vision
- **Evidence**: `src/alan/voice.py`; `src/tts_server.py`; `src/tts_server_piper.py`; MCP integration investigated in Phase 2a
- **Details**: Piper (default, ~150 MB, CPU-fast) and OmniVoice (~2.5 GB, GPU-class) both functional. `say()` returns reason not raise (degrade-not-raise pattern). Per new vision: STT not required; TTS preserved.

### 1.4 Configuration System ✅
- **Status**: Fully implemented
- **Evidence**: `src/alan/config.py`; `CONFIG_DIR`, `DATA_DIR`, `MODELS_DIR`, `ENV_FILE`, `SETTINGS_FILE`; `.env` + TOML settings; `load_settings()` + `_find_home()`
- **Details**: All paths resolved relative to `ALAN_HOME` or file location. `load_dotenv(ENV_FILE, override=False)`. Settings management is mature and cross-platform (WIN32/macOS/Linux path handling tested).

### 1.5 Permission Gate ✅ (Enhanceable)
- **Status**: Core pattern implemented; extendable for autonomous actions
- **Evidence**: `src/alan/permissions/gate.py`; `Policy`, `RiskLevel`; never-skips design; denial degrades plan
- **Details**: Every capability checked before execution; `AgentResult(success=False, reason="...")` on denial. For autonomous agent: needs expansion to "approve once per capability type, then auto-allow within bound" plus "high/critical risk always requires explicit approval per occurrence."

### 1.6 Event Bus / Tracing ✅
- **Status**: Fully implemented
- **Evidence**: `src/alan/core/events.py`; `EventBus`, `JsonlTrace`; all components emit JSONL events
- **Details**: Complete audit trail of every operation. Essential for autonomous agent: debug, audit, recovery. Trace includes: `input_received`, `memory_retrieved`, `plan_generated`, `gate_check`, `capability_start`/`capability_end`, `memory_store`, `response_generated`.

### 1.7 Lessons / Recovery ✅
- **Status**: Implemented; enhanceable for autonomous recovery
- **Evidence**: `src/alan/lessons.py`; `LessonStore`, `render_hint`; orchestrator records lessons from success/failure
- **Details**: "What did not work, why, and what eventually did are recorded." For autonomous agent: enables "don't retry same broken path; start where last attempt stopped."

---

## 2. Requirements Analysis — Partially Implemented

### 2.1 Scheduled Tasks ❌ (Completely Missing)
- **Status**: None
- **Evidence**: No scheduler module in Alan; `src/alan/core/scheduler.py` exists but only for internal event timing, not user-configured cron-like tasks
- **Gap**: Alan has no "launch at startup," "run at 9am," "every 2 hours" capability. Required for autonomous desktop agent.

### 2.2 Event-Driven Triggers ❌ (Completely Missing)
- **Status**: None
- **Evidence**: No trigger system; no webhook support; no file-change detection; no app-launch detection
- **Gap**: Alan cannot react to: "when Chrome launches," "when file X changes," "when webhook POSTed," "on Windows startup." Required for autonomous agent.

### 2.2 Screen Perception ❌ (Completely Missing)
- **Status**: None
- **Evidence**: No screen capture; no vision LLM integration; `tools/browser/` exists but sidecar pattern not realized; no vision module in `src/alan/tools/`
- **Gap**: Alan has no "what's on screen" capability. Required for: "understand desktop applications," "identify interface elements," "read visible information," "detect application states and errors." New: Must combine Windows UI Automation + computer vision.

### 2.3 Computer Control ❌ (Completely Missing)
- **Status**: None
- **Evidence**: No mouse/keyboard automation; no window management; no app switching; no browser automation beyond stub `tools/browser/`
- **Gap**: Alan has zero computer use capability. Required for: "mouse movement and clicking," "keyboard input and shortcuts," "scrolling," "window management," "application switching," "browser automation," "desktop application interaction," "multi-step workflows." New: Must investigate Windows UI Automation, Playwright, CUA drivers, PyAutoGUI.

### 2.4 Autonomous Execution Plan ❌ (Completely Missing)
- **Status**: Planner exists but not for multi-step autonomous operation
- **Evidence**: `src/alan/core/planner.py`; `HeuristicPlanner` creates steps for single `ask()` only; no `start_task()`/`pause_task()`/`resume_task()`/`cancel_task()` API
- **Gap**: Alan can plan one turn at a time via `ask()`, but cannot "understand objective → create execution plan → interact → observe → verify → continue" cycle without user intervention each turn.

### 2.5 Supervisor/Background Process ❌ (Completely Missing)
- **Status**: None
- **Evidence**: Alan is CLI-only; terminates when command finishes; no Windows service; no background supervisor; no `ALAN_HOME` daemon
- **Gap**: For autonomous agent: Alan needs a lightweight background supervisor that: launches at Windows startup; runs scheduled tasks; reacts to events; wakes main intelligence only when needed; persists across sessions.

### 2.6 Permission Controls for Autonomous Actions ⚠️ (Partially Implemented)
- **Status**: Capability gate exists but not fine-grained for autonomous operations
- **Evidence**: `src/alan/permissions/gate.py`; `RiskLevel` (LOW/MEDIUM/HIGH/CRITICAL); per-capability approval tracking beginning
- **Gap**: Current gate is per-request ("deny degrades plan"). For autonomous agent: needs "approve once per capability type for unattended runs" + "high/critical risk: always explicit per-occasion" + "destructive action: always confirm before execute."

### 2.7 Crash Recovery / Restart ❌ (Completely Missing)
- **Status**: None
- **Evidence**: Alan exits when CLI exits; no persistent state beyond session JSON + lessons; no "resume after crash" capability
- **Gap**: If Alan crashes or Windows restarts, ongoing task is lost. Autonomous agent must: capture state before each step; persist to long-term memory; on restart: check for paused/resumable tasks.

### 2.8 CUA / Computer Use Architecture ❌ (Completely Missing)
- **Status**: None investigated yet
- **Evidence**: No CUA driver integration; no Windows UI Automation wrapper; no Playwright-based desktop control; no PyAutoGUI bridge
- **Gap**: This is a entirely new capability area. Required architecture: supervisor + screen perception + computer control, all modular and interchangeable.

---

## 3. Requirements Analysis — Which Existing Repositories Help

| Repository | Relevant For | Status | Integration Effort |
|-----------|-------------|--------|-------------------|
| **VoiceStudio** (C:\work\github-repos\07-voice-and-media\VoiceStudio) | TTS preservation; optional voice notifications | ✅ Already assessed; Piper/OmniVoice functional | Low — just keep existing TTS sidecar working |
| **Qwen3-TTS** (C:\work\Qwen3-TTS) | Alternative TTS engine | ✅ Verified experimental | Low — optional engine swap |
| **agent-vision-toolkit** (C:\work\agent-vision-toolkit) | Sidecar patterns; vision infrastructure | ⚠️ Patterns only; no production vision | Medium — refactor sidecar management |
| **deepseek-harness** (C:\work\deepseek-harness) | Agent orchestration patterns | ✅ Conceptual patterns only | Low — borrows ideas, not code |
| **agent-browser-workspace** (C:\work\agent-browser-workspace) | Browser automation sidecar | ✅ Sidecar protocol ideas | Low — browser-only; not desktop |
| **vibecoder** (C:\work\vibecoder) | Minor prompt/UI patterns | ✅ Minor | Negligible |
| **9router** (C:\work\9router) | Not relevant | ❌ | Negligible |
| **Alan itself** (C:\work\Alan) | Current architecture foundation | ✅ Strong foundation | — |

**Top recommendation**: Start with Alan's existing foundation (runtime, memory, permission gate, event bus) and add the four missing pillars: scheduler, screen perception, computer control, and supervisor.

---

## 3. Requirements Analysis — Completely Missing

| Requirement | Priority | Effort Estimate | Dependent Repos |
|------------|----------|-----------------|-----------------|
| **Windows Task Scheduler / auto-start** | P0 — Critical | 1 week | None (Windows API) |
| **Screen capture + vision** | P0 — Critical | 2-3 weeks | agent-vision-toolkit (patterns); need vision LLM (Ollama etc.) |
| **Windows UI Automation** | P0 — Critical | 1-2 weeks | Windows SDK; no repo yet |
| **Computer control (mouse/keyboard)** | P0 — Critical | 2-3 weeks | PyAutoGUI; CUA driver; Playwright |
| **Supervisor/background process** | P0 — Critical | 1 week | None (Windows service fundamentals) |
| **Autonomous execution cycle** | P1 — High | 1-2 weeks | Alan's existing planner + memory |
| **Permission system for autonomous** | P1 — High | 1 week | Alan's gate expansion |
| **Crash recovery / state persistence** | P1 — High | 1 week | Alan's lessons + memory |
| **TTS notifications (optional)** | P2 — Medium | 3-5 days | Piper/OmniVoice (existing) |
| **Webhook / external triggers** | P2 — Medium | 3-5 days | None (HTTP server fundamentals) |

---

## 4. Summary: Alan's Current Posture

| Category | Status | Gap | Remediation |
|----------|--------|-----|-------------|
| **Intelligence runtime** | ✅ Complete | — | None needed |
| **Memory** | ⚠️ Partial | Vector semantic memory | Add in Phase 1 (already in roadmap) |
| **TTS** | ✅ Complete | — | Preserve Piper/OmniVoice |
| **Scheduled tasks** | ❌ Missing | Full scheduler + auto-start | New module (Week 1) |
| **Event-driven triggers** | ❌ Missing | Full trigger system | New module (Week 1) |
| **Screen perception** | ❌ Missing | Full vision capability | New module (Weeks 2-4) |
| **Computer control** | ❌ Missing | Full desktop interaction | New module (Weeks 2-4) |
| **Autonomous execution cycle** | ❌ Missing | Plan → execute → observe → verify → continue | New module (Weeks 3-5) |
| **Supervisor/background process** | ❌ Missing | Windows Service + lifecycle | New module (Week 1) |
| **Permission for autonomous** | ⚠️ Partial | Fine-grained for autonomous actions | Expand gate (Week 1) |
| **Crash recovery** | ❌ Missing | State persistence across crashes | New module (Week 1) |
| **CUA technology investigation** | ❌ Missing | UI Automation + Playwright + PyAutoGUI | Investigation phase (Week 1) |

**Overall**: Alan has a **strong intelligence foundation** (runtime, memory, TTS, permission gate, event bus) but is **missing the four critical autonomous pillars**: supervisor, screen perception, computer control, and scheduled triggers. The new vision makes these P0 (must-have) items.

---

## 5. Immediate Actions (Before Roadmap Reboot)

1. **Investigate CUA technologies** (document in `11-cua-technology-assessment.md`)
2. **Design supervisor architecture** (document in `12-scheduler-and-trigger-assessment.md`)
3. **Audit existing code for modularity points** (where to inject new pillars without breaking existing)
4. **Preserve TTS functionality** — ensure Piper/OmniVoice still work during autonomous rework
5. **Do NOT install dependencies or download models** per audit rules