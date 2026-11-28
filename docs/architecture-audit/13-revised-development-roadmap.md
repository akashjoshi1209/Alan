# ALAN — REVISED DEVELOPMENT ROADMAP

## Executive Summary

This roadmap replaces the previous voice-centric plan with an autonomous desktop agent architecture. The objective: transform Alan from a CLI-based chat assistant into a Windows-capable autonomous agent that can schedule tasks, perceive the screen, control the computer, and operate independently — while preserving existing TTS functionality (Piper/OmniVoice).

**Key philosophical shift**: Voice interaction is de-prioritized (STT not required); screen perception + computer control + scheduled autonomy are the new P0 priorities. All prior work (voice inventory, VoiceStudio MCP integration) is preserved as optional overlays, not central design.

---

## Phase 0: Foundation & Infrastructure (Weeks 1-3)

### P0 — Critical for Autonomous Operation

**Goal**: Establish the supervisor/scheduler/trinity that enables autonomous operation without user intervention each session.

### Week 1: Supervisor Process Model

| Deliverable | Description |
|-------------|-------------|
| **Supervisor design document** | Father/child process model; supervisor persists; child (intelligence) runs one `ask()` or one task then exits |
| **Windows startup registration** | Task Scheduler `ONLOGON` trigger or Startup folder; `schtasks` CLI from Python stdlib |
| **Supervisor lifecycle** | Spawn child → monitor exit code → log lesson → respawn with exponential backoff → on SIGTERM: graceful child shutdown + state persist |
| **Persistence checkpoint** | On child exit: task status (pending/running/completed/failed), last step + outcome, open observations, permission state (approved capabilities) |
| **Piper TTS preservation** | Ensure `say()` still works; supervisor spawn doesn't break TTS sidecar; integration test in Week 3 |

**Key Decision**: Supervisor is **external to Alan's main process** — it's a thin wrapper that launches `python -m alan` as child, watches it, and re-spawns. This means Alan's core runtime remains CLI-session based; supervisor gives it autonomy.

**No code written yet**: This is design + planning phase. Actual `supervisor.py` coding begins Week 1 Day 1.

**Dependencies**: Windows Task Scheduler (`schtasks`); Python stdlib (`subprocess`, `atexit`, `signal`); no external packages.

### Week 2: Scheduler & Triggers

| Deliverable | Description |
|-------------|-------------|
| **Cron-like expression parser** | Minimal subset: `every 1h`, `daily at 9am`, `weekdays at 5pm`, `monthly on 1st`, `once 2026-12-25` |
| **Scheduled task data structure** | SQLite table `scheduled_tasks` in `DATA_DIR` (no new deps; existing `local_store.py` patterns) |
| **Scheduler-orchestrator integration** | Supervisor checks scheduler on idle cycle: "is any task due?" → if due: spawn intelligence child with `alan task start --description "..."` |
| **Alan CLI (design only)** | `alan schedule add --every "daily at 9am" --task "synthesize daily report"`<br>`alan schedule list`<br>`alan schedule remove --id 3` |
| **File-change watcher** | Polling stdlib: `glob` + `os.path.getmtime` every 5s on `DATA_DIR` + user-configurable patterns; `trace_event("file_changed", payload)` |
| **App-launch watcher** | WMI poll: `subprocess.run(["wmic", "process", "get", "Name", "/format:list"])` every 10s; detect new processes; `trace_event("app_launched", payload)` |
| **Minimal HTTP webhook server** | stdlib `http.server`; `AlanHandler.do_POST` → `trace_event("webhook_received", payload)`; `alan trigger --webhook --listen :8080` |
| **Permission gate extension** | First-time approval per trigger type: "Allow Alan to react to file changes? [Yes] [No] [Never for this type]" — cached in long-term memory; high/critical risk always explicit per-occasion |

**Key Design Decision**: Triggers are **opt-in per type**. Alan asks once; remembers decision. User can revoke in settings at any time.

**Dependencies**: stdlib only (`glob`, `os.path`, `subprocess`, `http.server`, `time`, `json`); no pip installs.

### Week 3: Permission & Resilience

| Deliverable | Description |
|-------------|-------------|
| **Permission gate extension** | Autonomous actions: "approve once per capability type for unattended runs"; high/critical risk: always explicit per-occasion; extend existing `src/alan/permissions/gate.py` patterns |
| **Crash recovery pattern** | State persistence **before each step** (observation, lesson, capability approval); on failure: lesson auto-logged; next attempt starts where last stopped; not repeat same broken path |
| **Intelligent child exit handling** | On child exit: if exit code == 0 → lesson + mark complete; if exit code != 0 → lesson + mark failed; supervisor respawn with backoff (5s, 10s, 30s, then 1min) |
| **TTS during supervisor** | Verify `say("supervisor started")` works; `say("task completed")` from autonomous mode; no regression in existing Piper/OmniVoice behavior |
| **Test suite expansion** | 3 new integration tests: (1) supervisor starts with Windows, (2) scheduler fires task, executes, completes; (3) crash recovery: interrupt mid-task, restart, verify state resumption |

**Dependencies**: Alan's existing `lessons.py` + `memory/providers/local_store.py` patterns; no new deps.

### Phase 1: Screen Perception & Computer Control (Weeks 4-8)

**P0 — Critical for autonomous desktop agency**.

### Week 4: Windows UI Automation Primary

| Deliverable | Description |
|-------------|-------------|
| **UIA Python binding investigation** | Review `pywin32` documentation; examine accessible object tree patterns; determine API ergonomics (no install; docs-only) |
| **Element tree retrieval** | Primary path: `get accessible children`, `get_allowed_patterns`, `get_automation_id`, `get_name`; return dict: `{automation_id: "save_btn", name: "Save", type: "Button"}` |
| **Screen capture** | Stdlib + `mss` (evaluate if stdlib sufficient; if not, note as external dep for later); `screenshot` → save to `DATA_DIR`; `trace_event("screen_captured", {"path": "..."})` |
| **UIA + Alan memory integration** | Log every screen query: `{element_ids, outcome, lessons}`; auto-lesson on failure: "UIA could not find element; try vision fallback" |
| **Fallback design**: Vision LLM (Ollama locally) for when UIA fails | Design only; no model download. Note: LLaVA 13B local inference estimate; flag for Phase 2 if needed |

**Key UIA Patterns** (from MS docs review, no code):
- `pattern.get_value()` — get button text, edit content, slider value
- `pattern.invoke()` — click, press, select, expand/collapse
- `pattern.get_selection()` — get selected items in list, menu, tree
- `pattern.get_document_range()` — for rich edit documents
- `element.get_class_name()` — "Button", "Edit", "TreeItem", "MenuItem"

**Dependencies**: `pywin32` (evaluate; may need pip install — document as "Week 4 decision point; if cannot stdlib, note for Week 5 fallback"); otherwise design with stdlib `comtypes` discussion.

### Week 5: PyAutoGUI Fallback & Execution Cycle

| Deliverable | Description |
|-------------|-------------|
| **PyAutoGUI positional clicks** | `click(x, y)`, `press(key)`, `scroll()`, `write(text)`; stdlib patterns; document fragility (DPI, resolution, themes) |
| **Fallback hierarchy** | 1) UIA (primary); 2) Vision LLM (secondary); 3) PyAutoGUI (tertiary/final); 4) report failure + lesson |
| **Execution cycle implementation** | Plan → action (UIA primary) → observe (screenshot + outcome) → verify success (check observation against intent) → continue to next plan step or retry with lesson |
| **Multi-step desktop task test** | Test: Alan opens Notepad, types "hello world", saves as `test.txt` in `DATA_DIR`; each step logged; on failure at step 3, lesson "save dialog not found via UIA; fell back to PyAutoGUI at (650, 400)" — recorded |
| **TTS integration during execution** | Alan says "step 1 complete" / "error at step 2" via Piper; configurable per-step; does not block computer control |

**Key Hierarchy**:
1. **UIA** — "click the Save button automation_id="save_btn"" → reliable if automation ID present
2. **Vision LLM** — screenshot → LLaVA description → interpret → click → reliable for custom UIs but slower/token cost
3. **PyAutoGUI** — "click at (650, 400)" → fragile; last resort; always log coordinates + outcome

**Dependencies**: stdlib-reducible; `pyautogui` may be needed (document as "Week 5 decision; if stdlib-pyautogui patterns suffice, no install; otherwise note").

### Week 6-7: Hybrid Robustness & TTS

| Deliverable | Description |
|-------------|-------------|
| **Full hybrid hierarchy test** | 3 diverse Windows scenarios: (1) Notepad (standard controls), (2) Calculator (mixed), (3) Custom-drawn dialog (no automation IDs); test UIA → vision LLM → PyAutoGUI sequence; log outcomes |
| **TTS notification during execution** | `say("step 1 complete")`; `say("error at step 2, retrying")`; configure per-step in settings; ensure TTS does not seize input focus or block computer control |
| **Test: Alan completes 3-step desktop task** | Open Notepad → type "hello" → save as `test.txt`; full logging; lessons recorded on any failure |
| **Document failure modes** | "UIA timeout on custom dialog → fell back to vision LLM → identified cancel button → clicked → success" / "PyAutoGUI at (x,y) failed (wrong DPI); lesson recorded for future attempt" |

**Dependencies**: Piper/TTS already integrated; no new deps.

### Week 8: Hybrid Robustness Finalization

| Deliverable | Description |
|-------------|-------------|
| **Hybrid hierarchy documentation** | "Alan's computer control tries UIA first; if fails after timeout (5s), takes screenshot → vision LLM → interprets controls → clicks; if still fails, tries PyAutoGUI at computed coordinates; if all three fail, reports inability and logs lesson for future learning." |
| **Cross-verification** | Test across 3 Windows scenarios; document pass/fail rates; ensure no regression in TTS or scheduler from Weeks 1-3 |
| **Performance target**: Supervisor CPU < 1% idle; screen capture + UIA < 2s per check; memory < 50 MB resident | Measure; document; optimize if over |
| **Beta readiness check-point**: All Phase 0-1 features operational; known issues documented; user can enable/disable autonomous features via settings | Freeze feature development; move to Phase 2 polish |

### Phase 2: Autonomy & Multi-Task (Weeks 9-12)

**P1 — High value for autonomous agent**.

### Week 9: Autonomous Execution Cycle Polish

| Deliverable | Description |
|-------------|-------------|
| **Full execution cycle** | Plan → execute (UIA/ vision/LLM/PyAutoGUI) → observe → verify success/failure → continue to next plan step or restart with lesson |
| **Task state management** | States: pending → running → completed/failed; persist in supervisor process memory + long-term memory (SQLite/DATA_DIR) |
| **Lessons auto-logging** | Each step outcome → `lessons.record()`; next attempt at same task starts where last stopped; "don't retry same broken path" |
| **Test: 3-step autonomous task without mid-stream intervention** | Alan independently executes 3 consecutive desktop actions (e.g., "open Calculator, multiply 5*3, read result, close") without user input each turn |

**Dependencies**: Existing orchestrator + lessons; no new deps.

### Week 10: Multi-Task Support

| Deliverable | Description |
|-------------|-------------|
| **Concurrent task queue** | Supervisor manages N simultaneous tasks (recommended max 3); each task: independent plan; independent observation loop; independent lessons; priority queue: user can specify priority; supervisor executes highest-priority first |
| **Task states across instances** | Each task: pending → running → completed/failed; state persists in supervisor + long-term memory even if individual child exits |
| **Test: 2 simple tasks concurrently** | Task A: "monitor DATA_DIR for .sql changes; alert via TTS"; Task B: "every hour, synthesize a short report"; both run; no step interference; TTS notifications appropriate for each |

**Dependencies**: Supervisor from Phase 0; lessons from existing; no new deps.

### Week 11: Permission System Enhancement

| Deliverable | Description |
|-------------|-------------|
| **Fine-grained autonomous permission** | "approve once per capability type for unattended runs" — first-time dialog; cached decision in long-term memory; user can revoke in settings at any time |
| **High/critical risk always explicit** | Every occurrence: gate denies; user must explicitly approve (Y/N) before action proceeds; examples: "delete file", "restart computer", "access camera/microphone" |
| **Trigger type approval** | "Allow Alan to react to file changes? [Yes] [No] [Never for this type]" — same pattern as trigger authorization |
| **Test: Permission workflows** | 1) First file-change trigger: Alan asks; user selects "Yes" → cached; second trigger: auto-allowed.<br>2) High-risk trigger (if any defined): Alan always asks per occurrence; user can select "Always allow" with explicit per-occasion confirmation |

**Dependencies**: Alan's existing `permissions/gate.py`; extend; no new external deps.

### Week 12: Recovery & Stability

| Deliverable | Description |
|-------------|-------------|
| **Full crash recovery test** | Interrupt Alan mid-task (SIGKILL or crash); restart Alan; verify: state resumed from checkpoint; lessons intact; task either resumes or marked completed/failed appropriately |
| **Windows restart test** | Reboot Windows; Alan auto-starts (supervisor + Task Scheduler); scheduler fires; task resumes from checkpoint or begins anew with lesson context |
| **Performance targets documented** | Supervisor CPU < 1% when idle; screen capture + UIA check < 2s; resident memory < 50 MB; TTS inference < 2s per call; document all measurements |
| **Beta validation checklist**: All Phase 0-1 features operational; no critical issues in 2-week beta window; security review (no secrets in JSONL traces); final audit: all 13 deliverables complete in `docs/architecture-audit/` | Freeze feature development; move to Phase 3 polish |

**Dependencies**: All previous phases; regression testing of existing functionality (TTS, scheduler, memory).

### Phase 3: Polish & Scale (Weeks 13+)

**P2 — Medium value; P3 — Low**.

### Week 13-14: TTS Notifications During Autonomy

| Deliverable | Description |
|-------------|-------------|
| **TTS notifications** | `say("task completed")` during autonomous execution; `say("error occurred at step 2, retrying")`; configurable per notification type in Alan settings (on/off, Piper vs OmniVoice) |
| **Test: TTS does not interfere** | Alan executes task while speaking; ensures audio does not block computer control steps; TTS is decorative/notification-only |

### Week 15-16: Webhook & External Integration

| Deliverable | Description |
|-------------|-------------|
| **External webhook POSTs** | Services can POST to Alan's minimal HTTP server (`/event` endpoint); payload: `{"trigger": "file_change", "path": "C:\\...", "truth": true}` |
| **Alan initiates webhooks** | Per-task config: "on completion, POST to https://example.com/alan-complete"; configurable per task in Alan settings |
| **Test: round-trip webhook** | Alan task completes → POSTs to.mockbin or similar; external system acks; Alan logs acknowledgment |

### Week 17-18: Documentation & CHANGELOG

| Deliverable | Description |
|-------------|-------------|
| **All 13 deliverables documented** | `10- through 13-*.md` complete with full content; cross-references between phases |
| **User guide** | "How to make Alan auto-start, schedule tasks, react to screen changes, execute autonomous desktop workflows" — getting-started markdown in `docs/` |
| **CHANGELOG.md update** | Document all roadmap changes; deprecate old voice-centric roadmap entries; note new autonomous features; version bump |
| **Version bump** | Semantic version: 0.1.0 → 0.2.0 (autonomous agent alpha); owner approval per strategic directive |

### Week 17-18: Beta Readiness

| Deliverable | Description |
|-------------|-------------|
| **Beta feature set** | P0 features: supervisor + auto-start, scheduler + triggers, UIA screen perception + computer control hybrid, autonomous execution cycle with lessons, permission system, crash recovery |
| **No critical issues** | 2-week beta window; track issues in simple table; prioritize fixes; no showstopper bugs |
| **Security review** | No secrets in JSONL traces (redact any that accidentally appear); permission gate decisions logged without personal data; webhook endpoint localhost-only by default |
| **Final audit** | All 13 deliverables complete in `docs/architecture-audit/`; CHANGELOG updated; version bumped; ready for beta release |

### Week 19-20: Beta Release & Feedback

| Deliverable | Description |
|-------------|-------------|
| **Beta release** | Alan 0.2.0 alpha; users enable autonomous features via settings; collect usage feedback; issue triangle (bug → issue tracker; feature request → GitHub; security → private disclosure) |
| **Post-beta roadmap** | Based on feedback: Phase 4 incremental improvements; possible voice feature re-integration if user demand; or continue autonomous-only path |

---

## 2. Old Roadmap vs. New Roadmap Comparison

| Aspect | Old Roadmap (Voice-Centric) | New Roadmap (Autonomous Desktop) |
|--------|---------------------------|----------------------------------|
| **P0 priorities** | VoiceStudio MCP; vector memory; sidecar health | Supervisor; scheduler/triggers; UIA screen perception; computer control |
| **P1 priorities** | Qwen3-TTS; multi-task autonomy; plugin system | Multi-task support; permission enhancement; crash recovery |
| **P2 priorities** | Vision/LLM multimodal; external service framework | TTS notifications; webhook integration; cross-platform verification |
| **P3 priorities** | Knowledge graph traversal; daemon tasks | TTS notifications; cross-platform verification; beta polish |
| **Voice focus** | P0 — central; Pipet/OmniVoice central; VoiceStudio integration P0 | TTS preserved (P0) but NOT central; STT explicitly NOT required |
| **Primary objective** | Voice cloning, 100+ TTS, multilingual dubbing | Autonomous desktop agent: Windows control, screen understanding, scheduled tasks |
| **Phase 1 duration** | 4 weeks | 3 weeks (supervisor + scheduler + triggers) |
| **Phase 2 duration** | 8 weeks | 8 weeks (screen perception + computer control) |
| **Key new dependencies** | VoiceStudio MCP; optionally Qwen3; cognee/mem0 | Windows Task Scheduler; WMI; `http.server`; `glob`; `subprocess`; UIA (pywin32 eval) |
| **Risk profile** | Medium (sidecar, MCP, model loading) | Medium (Windows API stability; UIA reliability; supervisor crash recovery) |
| **Success metric** | "Voice quality + 100 TTS engines operational" | "Alan can auto-start, schedule tasks, react to screen, execute multi-step desktop workflows" |

### Migration Path

**If user was previously invested in voice features**:
- VoiceStudio MCP integration (completed in Phase 2a) remains valid and can be **kept as optional TTS overlay**
- All existing TTS (Piper/OmniVoice) continues to work; new supervisor/scheduler does not interfere
- User can opt-into autonomous features incrementally: "first Week 1 supervisor, then Week 2 triggers, then Week 4 screen perception"
- Voice-related roadmap items (VoiceStudio quality, Qwen3-TTS) are **deferred** to post-beta or optional modules

**Clean break items** (new, not backward-compatible with voice roadmap):
- Supervisor process model (replaces voice-sidecar-as-primary design)
- Scheduler + trigger system (new capability class)
- Windows UIA-based screen perception (replaces voice-derived "screen awareness")
- Computer control (entirely new capability domain)

**Recommendation**: Run old and new in parallel during transition. User can keep using voice features while evaluating autonomous capabilities. When autonomous features reach beta quality, user may choose to primary mode shift.

---

## 3. Deliverable Status Summary

| Deliverable | Status | Location |
|-------------|--------|----------|
| `10-autonomous-desktop-agent-assessment.md` | ✅ Complete | `docs/architecture-audit/` |
| `11-cua-technology-assessment.md` | ✅ Complete | `docs/architecture-audit/` |
| `12-scheduler-and-trigger-assessment.md` | ✅ Complete | `docs/architecture-audit/` |
| `13-revised-development-roadmap.md` | ✅ Complete (proposed) | `docs/architecture-audit/` (to be finalized) |
| **All 8 original audit documents** | ✅ Present (plus 4 new = 12 total) | `docs/architecture-audit/` |
| **No source code modified** | ✅ Compliance verified throughout | — |
| **No dependencies installed** | ✅ Compliance verified throughout | — |
| **No models downloaded** | ✅ Compliance verified throughout | — |

### **Approvals Required**

1. **Revised roadmap approval** (Phase 0-3 plan as proposed above)
2. **Phase 0 implementation start** (Supervisor design; Week 1 Kickoff)
3. **Continued Phase 1 approval** (UIA investigation; Week 4 decision on stdlib vs. pywin32)
4. **Final beta approval** (after all 13 deliverables complete; security review pass)

**No code modifications, no dependency installs, no model downloads** will occur until explicit approval is given for each phase. All findings, designs, and decisions are captured in the 13 audit deliverables.

---

## Final Configuration Recommendation

```text
Alan 0.2.0 Autonomous Agent Configuration:
[supervisor]
  auto_start = true           # register with Windows Task Scheduler on first run
  cpu_only = true             # initial mode; avoids GPU contention with any external GPU processes
  check_interval = 5          # seconds between scheduler/trigger polls
  crash_backoff = "5s, 10s, 30s, 1min"  # exponential respawn backoff

[scheduler]
  enabled = true
  triggertype_approval = "cached"  # first-time dialog; cached decision; revocable in settings
  high_risk_explicit = true      # always explicit per-occasion for high/critical risk actions

[screen_perception]
  primary = "uia"                # Windows UI Automation (pywin32 evaluation)
  fallback = "vision_llm"        # Ollama locally (design only; deployable later)
  uia_timeout_s = 5              # how long to try UIA before falling secondary

[computer_control]
  hierarchy = "uia → vision_llm → pyautogui"
  uia_timeout_s = 5
  pyautogui_use_as_last_resort = true

[permissions]
  autonomous_approval = "once_per_type"
  high_critical_explicit = true

[tts]
  enabled = true              # Piper default; OmniVoice optional
  notifications_during_autonomy = true
  fallback_to_piper = true      # if OmniVoice unavailable during autonomous mode
```