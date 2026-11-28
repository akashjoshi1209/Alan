# PHASE_0C — INTELLIGENCE AUDIT (READ-ONLY AUDIT)

**Status:** Complete — verified against source code  
**Date:** 2026-11-20  
**Classification:** INFORMATIONAL  
**Restriction:** READ-ONLY. No source modified.

---

## 1. Orchestrator Request Lifecycle

**`Orchestrator.run()`** (`src\alan\core\orchestrator.py:303`) — the single request pipeline:

```
REQUEST_STARTED
  -> _recall()                  (memory retrieval, top_k, relevance gate)
  -> lesson_hint()              (prior failures for similar tasks)
  -> _plan_request()            (HeuristicPlanner: intent, steps, category, complexity)
  -> router.route()             (model selection with privacy filter + failover)
  -> _execute_step() per step   (tool execution through registry + gate)
  -> _memory_decision()         (what to persist, before model answers)
  -> router.complete()          (generate reply)
  -> _attach_delegation_record() (vibecoder report appended)
  -> _note_failure/_note_success() (lesson learning)
  -> REQUEST_FINISHED
```

Returns `AgentResult(output, agent, success, steps, artifacts, memory_writes)`.

**Key design rules** (orchestrator.py:10-25):
- Gate is never skipped; denial degrades the plan rather than aborting.
- Model is chosen by router, never assumed.
- Memory is decided before model answers; model never sees uncommitted writes.
- Nothing raises at boundary — `AgentResult(success=False)` degrades gracefully.

---

## 2. ModelRouter Interfaces

**`ModelRouter`** (`src\alan\models\router.py:93`):
- `eligible(request)` — filters providers by privacy (`local_only`/`allow_remote`), circuit breaker state, availability. Scores by `(prefer, specialist, priority, locality)`.
- `route(request)` — returns single best provider or raises `NoModelAvailable`.
- `complete(messages, system, request)` — generates reply with failover (max 3 attempts), returns `(reply, provider, meta)` with `retry_count`, `fallback`, `attempts`.
- `stream(messages, system, request)` — streaming generator with failover; cannot recover mid-stream after partial output.
- Circuit breaker: `CircuitBreaker` with OPEN/HALF_OPEN/CLOSED states, threshold=3 failures, cooldown=30s.

**`RoutingRequest`** (`router.py:54`): `prompt_tokens`, `category` (ModelCategory), `local_only`, `allow_remote`, `max_latency_ms`, `complexity`, `prefer`.

**`ModelProvider`** (`src\alan\interfaces\model.py:36`): Abstract interface with `chat()`, `stream()`, `available()`, `supports(category)`, `priority()`, `describe()`, `close()`. `local` property indicates on-machine execution.

**`as_model_provider()`** (`model.py:165`): Adapts existing `llm.Provider` to `ModelProvider`. Infers categories from model name if not configured.

---

## 3. LLM Streaming Support

**`ModelProvider.stream()`** (`model.py:64-68`): Default implementation yields `chat()` result as a single chunk (non-streaming fallback). Providers can override for true streaming.

**`ModelRouter.stream()`** (`router.py:466-617`): True streaming with failover. Yields chunks from first provider that begins streaming. Returns `_StreamResult` wrapper exposing `provider`, `retry_count`, `fallback`.

**`Alan.stream()`** (`src\alan\assistant.py:557`): Decouples generation from consumer lifecycle:
- Claims turn ownership eagerly via `_turn_cond`.
- Spawns generation worker pushing chunks into bounded queue (maxsize=100, backpressure).
- Consumer iterator reads chunks; `close()` signals cancellation.
- Watchdog timer (3s) reclaims abandoned streams.
- If `requires_capability()` is true, escalates to full `ask()` pipeline.
- **No tool execution on stream path** — tool-using requests go to `ask()`.

**`_stream()`** (`llm/base.py`): Provider-level streaming implementation (referenced by `assistant.py:724`).

---

## 4. Conversation Identifiers

| Identifier | Source | File:Line | Scope |
|---|---|---|---|
| `session_id` | `time.strftime("session-%Y%m%d-%H%M%S")` | `assistant.py:152` | Per Alan instance |
| `conversation_id` | `ConversationContext.conversation_id` | `assistant.py:49` | Per conversation (multi-conversation support) |
| `trace_id` | `new_trace()` (uuid4-based) | `core/events.py` | Per request, emitted on bus |
| `memory.session_id` | `MemoryItem.session_id` | `interfaces/types.py:146` | Scoped memory retrieval |

**`ConversationContext`** (`assistant.py:42`): Holds `conversation_id`, `session_id`, `history`, `system_prompt`, `memory_queue`, `metadata`. Multiple contexts supported via `self._contexts` dict.

---

## 5. Memory Retrieval

**`Orchestrator._recall()`** (`orchestrator.py:828`):
- Single search call (not two — fixed a prior double-search regression).
- Uses `MemoryAccessContext(conversation_id=session_id, user_id, permitted_scopes)`.
- Calls `memory.search(request, top_k, session_id, context)` with fallback overloads for older providers.
- Applies relevance gate via `memory.relevance.gate()` unless backend self-gates.
- Builds `context_block()` with `max_chars = max_context_tokens * 4`.

**`Orchestrator.lesson_hint()`** (`orchestrator.py:911`):
- Recalls prior failures from `LessonStore` for similar requests.
- Used by both planner (as context) and model (in system prompt).
- Public method — callable by streaming assistant without full planning.

**Memory providers** (`src\alan\memory\providers\`):
- `local_store.py` — SQLite default backend (no sidecar)
- `cognee_provider.py` — sidecar on port 8012
- `json_store.py` — dependency-free JSON fallback
- `mem0_provider.py` — mem0 over local vector store

**`MemoryObserver`** (`memory/observer.py`): Records tool calls and results to memory via event bus subscription.

**`MemoryItem`** (`interfaces/types.py:128`): `content, level (L0-L5), type, source, importance, privacy, session_id, project, metadata`.

---

## 6. Tool Execution

**`ToolRegistry`** (`src\alan\tools\registry.py`):
- `register_provider()` / `register_tool()` — register capability providers and individual tools.
- `invoke(handler, arguments, agent, session_id, trace_id, confirmer, confirm)` — checks gate first, then executes.
- `spec(name)` — returns `ToolSpec(name, description, input_schema, risk, timeout, tags)`.
- `specs()` — lists all registered tools.

**`_CAPABILITY_HANDLERS`** (`orchestrator.py:83`): Maps plan actions to tool names (e.g. `"camera.capture_frame" -> "camera.capture_frame"`, `"vision.analyze" -> "vision.analyze"`, `"web_search" -> "web.search"`).

**Tool risk levels** (`gate.py:223-254`): Reads SAFE, writes LOW_RISK, shell/MEDIUM_RISK, delete/browser.open HIGH_RISK, privileged FORBIDDEN.

---

## 7. Permission Handling

**`PermissionGate`** (`src\alan\permissions\gate.py:51`):
- `ceiling` — max risk permitted (MEDIUM_RISK default, can be raised to PRIVILEGED by operator only).
- `FORBIDDEN` — `shell.run_privileged`, `permissions.elevate` (always denied).
- `check(request)` — evaluates rules → policy → ceiling → guards → confirmation.
- `confirm` callback — interactive confirmer (ApprovalBridge for neon UI, terminal input for CLI).
- `auto_confirm` — bypasses confirmation prompts.

**`PermissionRequest`** (`interfaces/types.py:267`): `capability, risk, agent, session_id, trace_id, reason, arguments`.

**`PermissionDecision`**: `ALLOWED`, `DENIED`, `CONFIRMATION_REQUIRED`, `NOT_APPLICABLE`.

**`tools_disallowed(text)`** (`interfaces/types.py:42`): Regex detects explicit "no tools" requests; deterministic shortcuts and planner respect it.

---

## 8. Response Generation

**`Orchestrator.run()` answer phase** (`orchestrator.py:486-535`):
- Builds system prompt from plan, recalled memory, observations, lesson block.
- Appends memory write result notes (success/failure).
- Calls `router.complete(messages, system, request)`.
- Sanitizes raw tool-call syntax in reply (`_looks_like_raw_tool_call`).
- Attaches vibecoder delegation record if present.
- Records lesson (failure or success).

**`Alan.ask()`** (`assistant.py:450-546`): Full pipeline via orchestrator, stores memory, returns reply string. Turn ownership via `_claim_turn()`/`_release_turn()`.

**`Alan.stream()`** (`assistant.py:557`): Direct model streaming, skips planning unless capability needed. Memory retrieval still happens.

---

## 9. How Voice Requests Enter the Intelligence Pipeline

Voice input produces a **plain-text transcript** (whisper → `voice.listen()` → stdout). The transcript enters the pipeline exactly like a typed message:

```
Mic audio -> whisper sidecar (WebSocket) -> whisper_recorder.py:main() 
  -> transcript on stdout -> voice.listen() returns str 
  -> Alan.ask(transcript) or Alan.stream(transcript)
    -> Orchestrator.run(transcript)
      -> recall -> plan -> route -> execute -> memory -> answer -> TTS.speak(reply)
```

**No new capabilities required** — voice is an input modality, not a new tool. The transcript carries no elevated privileges.

**Existing voice CLI path** (`cli.py:980-1071`): `/voicemode` toggle calls `voice_mod.listen(voice_settings)`, checks exit phrases, feeds transcript into `user` variable for normal chat processing.

**Existing neon UI listen path** (`neon_server.py:839-891`): `POST /api/voice/listen` calls `voice.listen(settings)`, returns `{"ok": true, "transcript": "..."}`. Frontend puts transcript in textarea and calls `send()` → `/api/chat`.

---

## 10. Reusability for Voice Mode

**Reusable (existing):**
- Orchestrator `run()` — voice transcripts flow through unchanged
- ModelRouter with failover — voice replies use same routing
- Memory retrieval + lesson hints — voice turns get context
- Permission gate — voice input is plain text, no new risk
- `SpeechOutput` + TTS servers — talk-back already wired
- Turn ownership (`_turn_cond`) — prevents concurrent voice/text turns
- Event bus — voice turns emit same events for trace/observability

**Missing for natural conversational voice:**
- **Streaming TTS** — all synthesis is synchronous WAV; no token-by-token audio
- **Barge-in / interruption** — `SpeechOutput.stop()` exists but no VAD-based barge-in trigger
- **Continuous listening** — push-to-talk only; no wake-word or always-on VAD
- **Turn-taking arbitration** — no coordination between mic-open and TTS-playing states
- **Real-time speech processing** — Whisper is batch (utterance-at-a-time), not streaming
