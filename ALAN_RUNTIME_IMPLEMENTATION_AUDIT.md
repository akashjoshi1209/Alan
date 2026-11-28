# Alan â€” Runtime Implementation Audit

**Project:** `C:\Work\Alan`  
**Mode:** Strictly read-only. No modifications.  
**Objective:** Determine whether recently implemented features exist in, and are integrated with, the desktop application launched through `Alan.cmd â†’ .venv\Scripts\python.exe â†’ run_desktop.py`.

---

## Phase 1 â€” Identify all desktop implementations

### 1.1 Which entrypoint is used by the normal launcher

`Alan.cmd` (lines 30â€“39) handles a bare launch / double-click:

```cmd
if "%~1"=="" (
    if exist "%ALAN_HOME%\.venv\Scripts\python.exe" (
        "%ALAN_HOME%\.venv\Scripts\python.exe" -c "import PySide6" >nul 2>&1
        ...
        "%ALAN_HOME%\.venv\Scripts\python.exe" "%ALAN_HOME%\run_desktop.py"
    ) else if exist "%ALAN_HOME%\env\python\python.exe" (
        ...
        "%ALAN_HOME%\env\python\python.exe" "%ALAN_HOME%\run_desktop.py"
    )
)
```

**Normal desktop entrypoint: `run_desktop.py`** (not `run_desktop_neon.py`).

`run_desktop.py` (lines 11â€“14):
```python
from alan.desktop.main import main
...
main()
```

`src/alan/desktop/main.py` (line 9, 31):
```python
from .window import AlanDesktopWindow
...
window = AlanDesktopWindow()
```

So the **actual runtime path is:**

```
Alan.cmd â†’ .venv\Scripts\python.exe â†’ run_desktop.py â†’ alan.desktop.main.main() â†’ AlanDesktopWindow (window.py)
```

### 1.2 Which window class it instantiates

The normal launcher instantiates `AlanDesktopWindow` from `src/alan/desktop/window.py` (a PySide6 `QMainWindow`). It is a **terminal/chat-style desktop**, not the neon WebEngine UI.

`run_desktop_neon.py` instantiates `AlanNeonWindow` from `window_neon.py`, but **nothing in the tracked tree imports or launches `run_desktop_neon.py`**. `git grep` for `run_desktop_neon` returned only the file itself and its own import of `AlanNeonWindow`. No launcher, script, or test in the tracked tree references `run_desktop_neon.py` as an entrypoint. It is an orphaned alternative entrypoint.

### 1.3 Application architecture each window uses

| Desktop implementation | File | Window class | UI technology | Key runtime services started |
|---|---|---|---|---|
| Normal (launched) | `window.py` | `AlanDesktopWindow` | PySide6 `QMainWindow` + terminal widgets | `Alan` orchestrator, `SpeechOutput`, TTS sidecar (graceful defer if missing), scheduler, telegram |
| Alternative (orphaned) | `window_neon.py` | `AlanNeonWindow` | PySide6 `QMainWindow` + `QWebEngineView` + local HTTP server (port 8767) | `Alan` orchestrator, HTTP server, `SpeechOutput`, `AudioCoordinator`, `AudioEngine`, TTS sidecar, audio sidecar, system tray |
| Third (tkinter) | `window_tk.py` | `AlanDesktopWindow` | tkinter `Tk` | `Alan` orchestrator |

### 1.4 Whether the two desktop implementations share the same core services

Both `window.py` and `window_neon.py` construct `Alan()` from `alan.assistant`, which (when no `runtime` is supplied) calls `build_runtime()` from `alan.runtime`. `build_runtime` (runtime.py line 727) builds the complete system: event bus, gate, memory, router, registry, orchestrator, AMI components, tools, scheduler, etc. It attaches AMI components at line 1124:

```python
_attach_ami_components(runtime, ami_components)
```

And wires the orchestrator's routing to `routing_intelligence` at lines 714â€“717:
```python
orchestrator.routing = components["routing_intelligence"]
orchestrator.router = router
```

So both windows use the **same `build_runtime` composition root**, which means they share the same AMI-integrated orchestrator, router, registries, selection manager, and memory provider â€” **provided they are both constructed through `Alan()` with no runtime supplied.**

Evidence: `window.py` line 100: `self.alan = Alan(confirmer=confirm_proxy.confirm)`; `window_neon.py` line 188: `self.alan = Alan(confirmer=self.approvals.confirm, attach_trace=True, trace_name="desktop-events.jsonl")`. Both omit `runtime=`, so both build a fresh runtime via `build_runtime`.

### 1.5 Which implementation contains the recently developed ModelPanel

`ModelPanel` is defined in `src/alan/desktop/terminal.py` (lines 334â€“538), which is imported by `window.py` (line 20: `from .terminal import TerminalWidget`). `TerminalWidget.__init__` (line 565) creates `self.model_panel = ModelPanel(self.alan, self)`.

`ModelPanel` is **in the normal launcher path** (`window.py` â†’ `terminal.py` â†’ `ModelPanel`).

`window_neon.py` does **not** contain or import `ModelPanel` â€” it uses a WebEngine view served by `neon_server.py`, which exposes `/api/model`, `/api/memory`, `/api/providers` HTTP endpoints instead.

### 1.6 Whether any recent features exist exclusively in the alternative desktop implementation

Yes â€” several voice/audio features are implemented only in `window_neon.py`:
- Local HTTP server on port 8767 (`_start_http_server`)
- `QWebEngineView` central widget
- System tray (`QSystemTrayIcon`)
- `AudioCoordinator` + `AudioEngine` construction and `audio_engine.start()`
- Audio sidecar launch (`_start_audio_sidecar`, `env\audio\python`)
- TTS sidecar launch (`_start_tts_sidecar`, `env\tts\python`)
- Whisper voice sidecar lazy-start via `/api/voice/listen`
- `/api/model`, `/api/memory`, `/api/providers`, `/api/voice/*` HTTP endpoints

`window.py` lacks all of these. It has `SpeechOutput` + TTS sidecar (graceful defer) but no audio sidecar, no HTTP server, no WebEngine, no tray.

### 1.7 Entrypoint dependency diagram (from actual imports/calls)

```
Normal launcher path:
Alan.cmd
  â””â”€ .venv\Scripts\python.exe run_desktop.py
        â””â”€ alan.desktop.main.main()
              â”œâ”€ QApplication
              â”œâ”€ alan.desktop.window.AlanDesktopWindow (QMainWindow)
              â”‚     â”œâ”€ TerminalWidget (from .terminal)
              â”‚     â”‚     â”œâ”€ ModelPanel (lines 334-538) â† AMI Model Management UI
              â”‚     â”‚     â”œâ”€ MessageComposer
              â”‚     â”‚     â”œâ”€ EnergyCore
              â”‚     â”‚     â””â”€ sidebar nav buttons (Chat, Model, Memory, Settings, ...)
              â”‚     â”œâ”€ SpeechOutput (speech_output.py)
              â”‚     â”œâ”€ _start_tts_sidecar()  (tts-serve.ps1 â€” MISSING, graceful defer)
              â”‚     â””â”€ init_alan() â†’ Alan(confirmer=...)
              â”‚           â””â”€ build_runtime() (runtime.py)
              â”‚                 â”œâ”€ Orchestrator with routing=RoutingIntelligence (AMI)
              â”‚                 â”œâ”€ ModelRouter + provider_registry + model_registry
              â”‚                 â”œâ”€ SelectionManager, CapabilityManager, CostAuthorization
              â”‚                 â”œâ”€ RoutingIntelligence, ModelKnowledge, PerformanceLearner
              â”‚                 â”œâ”€ MemoryProvider (JSON store default)
              â”‚                 â””â”€ AMI attached to runtime at line 1124

Alternative (orphaned) path â€” NOT launched by anything:
run_desktop_neon.py
  â””â”€ alan.desktop.window_neon.AlanNeonWindow
        â”œâ”€ QWebEngineView + HTTP server (neon_server.py, port 8767)
        â”œâ”€ SpeechOutput
        â”œâ”€ AudioCoordinator + AudioEngine
        â”œâ”€ TTS sidecar + audio sidecar
        â””â”€ init_alan() â†’ Alan(...) â†’ build_runtime()  (same AMI root)

Third path â€” tkinter (not in normal launcher):
window_tk.py â†’ AlanDesktopWindow (tkinter Tk) â†’ Alan() â†’ build_runtime()

---

## Phase 2 & 5 â€” Feature integration matrix

### Legend for integration status
- **FULLY_INTEGRATED** â€” imported, constructed, wired to callbacks/events, and reachable through a real user action.
- **PARTIALLY_INTEGRATED** â€” imported and constructed, but not fully wired to a user action or backend effect.
- **IMPLEMENTED_BUT_DISCONNECTED** â€” source/test exists but is not imported or constructed by the normal launcher.
- **ALTERNATIVE_DESKTOP_ONLY** â€” exists only in `window_neon.py` / `neon_server.py`, not reachable via `run_desktop.py`.
- **TEST_ONLY** â€” exists only in tests.
- **NOT_FOUND** â€” no source found.
- **UNVERIFIED** â€” static trace cannot prove runtime integration.

| Feature | Source implementation | Normal launcher imports it? | Runtime instantiated? | User-accessible? | Integration status |
|---|---|---|---|---|---|
| `ModelPanel` | `terminal.py:334` | Yes (via `window.py:20` â†’ `TerminalWidget`) | Yes (`TerminalWidget.__init__` line 565) | Yes â€” "Model" sidebar nav | PARTIALLY_INTEGRATED |
| `ProviderRegistry` | `models/provider_registry.py` | Yes (via `build_runtime`) | Yes (`runtime.provider_registry`) | Indirectly via ModelPanel | FULLY_INTEGRATED |
| `ModelRegistry` | `models/model_registry.py` | Yes (via `build_runtime`) | Yes (`runtime.model_registry`) | Indirectly via ModelPanel | FULLY_INTEGRATED |
| `CapabilityManager` | `models/capability_manager.py` | Yes (via `build_runtime`) | Yes (`runtime.capability_manager`) | No direct UI | FULLY_INTEGRATED |
| `SelectionManager` | `models/selection_manager.py` | Yes (via `build_runtime`) | Yes (`runtime.selection_manager`) | Via ModelPanel local/cloud checkboxes | FULLY_INTEGRATED |
| `CostAuthorization` | `models/cost_authorization.py` | Yes (via `build_runtime`) | Yes (`runtime.cost_authorization`) | No direct UI | FULLY_INTEGRATED |
| `RoutingIntelligence` | `models/routing_intelligence.py` | Yes (via `build_runtime`) | Yes (`runtime.routing_intelligence`) | Indirectly via router | FULLY_INTEGRATED |
| `ModelKnowledge` | `models/model_knowledge.py` | Yes (via `build_runtime`) | Yes (`runtime.model_knowledge`) | No direct UI | FULLY_INTEGRATED |
| `PerformanceLearner` | `models/performance_learner.py` | Yes (via `build_runtime`) | Yes (`runtime.performance_learner`) | No direct UI | FULLY_INTEGRATED |
| `ModelIntentResolver` | `core/model_intent_resolver.py` | No â€” `OrchestratorConfig.model_intent_resolver=None` | Not instantiated | No | NOT_FOUND |
| AMI in orchestrator router | `orchestrator.py` `routing` attr | Yes | Yes (`orchestrator.routing`) | Via inference | FULLY_INTEGRATED |
| Memory search/recall | `alan.memory` providers + `Orchestrator._recall` | Yes | Yes (`runtime.memory`) | Via `/memory` command in terminal | FULLY_INTEGRATED |
| Memory write/remember | `Orchestrator._memory_decision`, `json_store.remember` | Yes | Yes | Via durable facts / explicit memory intent | FULLY_INTEGRATED |
| Memory access isolation | `memory/access.py` + `json_store` context filtering | Yes | Yes | Via session-scoped writes | FULLY_INTEGRATED |
| `AudioCoordinator` | `audio_coordinator.py` | Yes (`window_neon.py:21`) | No â€” only `window_neon` | No (normal launcher) | ALTERNATIVE_DESKTOP_ONLY |
| `AudioEngine` | `audio_engine.py` | Yes (`window_neon.py:212`) | No â€” only `window_neon` | No (normal launcher) | ALTERNATIVE_DESKTOP_ONLY |
| Audio sidecar (`env\audio\python`) | `audio_sidecar.py` + `audio-serve.ps1` | Referenced only in `window_neon.py` | No â€” not started by normal launcher | No | ALTERNATIVE_DESKTOP_ONLY |
| `SpeechOutput` | `speech_output.py` | Yes (`window.py:14`) | Yes (`window.py:75`) | Yes (speaks replies) | FULLY_INTEGRATED |
| TTS sidecar (`env\tts\python`) | `tts-serve.ps1` | Referenced in both windows | No â€” `tts-serve.ps1` is MISSING | Graceful defer | IMPLEMENTED_BUT_DISCONNECTED |
| `window_neon.py` / neon WebEngine UI | `window_neon.py` | No â€” orphaned entrypoint | No | No | ALTERNATIVE_DESKTOP_ONLY |
| `run_desktop_neon.py` | root | No | No | No | ALTERNATIVE_DESKTOP_ONLY |
| `window_tk.py` tkinter UI | `window_tk.py` | No | No | No | ALTERNATIVE_DESKTOP_ONLY |

---

## Phase 2 â€” Detailed feature tracing

### A. AMI â€” Adaptive Model Intelligence

All AMI components are **built in `build_runtime()`** (`runtime.py:727`) and **attached to the runtime** at line 1124 via `_attach_ami_components`. The orchestrator's `routing` is set to `routing_intelligence` at line 716, and the router is wired to registries at lines 710â€“712. This means the **actual request router/orchestrator used by the desktop is AMI-integrated**.

| Component | File/class | Imported by normal launcher? | Instantiated at runtime? | UI exposes it? | Status |
|---|---|---|---|---|---|
| `ProviderRegistry` | `models/provider_registry.py:40` | Yes (via `build_runtime:669`) | Yes (`runtime.provider_registry`) | Indirectly via ModelPanel providers table | FULLY_INTEGRATED |
| `ModelRegistry` | `models/model_registry.py` | Yes (via `build_runtime:671`) | Yes (`runtime.model_registry`) | Indirectly via ModelPanel models table | FULLY_INTEGRATED |
| `CapabilityManager` | `models/capability_manager.py` | Yes (via `build_runtime:673`) | Yes (`runtime.capability_manager`) | No direct UI | FULLY_INTEGRATED |
| `SelectionManager` | `models/selection_manager.py` | Yes (via `build_runtime:676`) | Yes (`runtime.selection_manager`) | Via ModelPanel local/cloud checkboxes (`_on_local_only`/`_on_cloud_only`, terminal.py 527â€“537) | FULLY_INTEGRATED |
| `CostAuthorization` | `models/cost_authorization.py` | Yes (via `build_runtime:679`) | Yes (`runtime.cost_authorization`) | No direct UI | FULLY_INTEGRATED |
| `RoutingIntelligence` | `models/routing_intelligence.py:29` | Yes (via `build_runtime:680`) | Yes (`runtime.routing_intelligence`) | Indirectly via inference routing | FULLY_INTEGRATED |
| `ModelKnowledge` | `models/model_knowledge.py` | Yes (via `build_runtime:687`) | Yes (`runtime.model_knowledge`) | No direct UI | FULLY_INTEGRATED |
| `PerformanceLearner` | `models/performance_learner.py` | Yes (via `build_runtime:690`) | Yes (`runtime.performance_learner`) | No direct UI | FULLY_INTEGRATED |
| `ModelIntentResolver` | `core/model_intent_resolver.py` | **No** â€” `OrchestratorConfig.model_intent_resolver=None` (runtime.py:1021) | Not instantiated | No | NOT_FOUND |

**Key integration evidence:** `RoutingIntelligence.resolve_once()` (`routing_intelligence.py:53`) calls `self._selection.resolve_prefer(trace_id)` (line 68) and `self._selection.resolve_mode(trace_id)` (line 69), so model selection from `SelectionManager` directly affects routing. `ModelPanel._on_local_only`/`_on_cloud_only` call `sm.set_local_only()`/`sm.set_cloud_only()` (terminal.py 527â€“537), which changes `resolve_mode`. So **model selection in the UI does affect subsequent inference** â€” but only when the user navigates to the "Model" page, which triggers `model_panel.refresh()` (terminal.py:700).

However, `ModelPanel.refresh()` reads `rt.selection_manager`, `rt.provider_registry`, `rt.model_registry` from `self.alan.runtime` (terminal.py:431). `self.alan` is set on the terminal at `window.py:80` (`self.terminal.alan = self.alan`) **after** `init_alan()` at line 78. `ModelPanel.__init__` calls `self.refresh()` at line 347, but at that point `self.alan` is `None` (terminal.py:564â€“565), so refresh returns early (terminal.py:429â€“430). Refresh is re-invoked when the user clicks "Model" (`_select_page` line 700) and when `window.py:81` calls `self.terminal.model_panel.refresh()` after `self.alan` is set. So the panel is populated at runtime.

**Verdict for AMI:** FULLY_INTEGRATED at the runtime layer. The ModelPanel UI surface is PARTIALLY_INTEGRATED (constructed and wired, but only populates when the "Model" nav is clicked; no live model-switcher in the chat stream).

### B. Model Management UI

`ModelPanel` (`terminal.py:334â€“538`) is constructed in `TerminalWidget.__init__` (line 565) with `self.alan` (which is `None` at construction) and added to the layout at line 663 (`layout.addWidget(self.model_panel, 1)`). It is hidden by default (line 566) and shown when the user clicks the "Model" sidebar button (`_select_page("Model")`, line 699â€“700).

- **Model discovery and provider/model listing:** `refresh()` lists providers from `rt.provider_registry.all()` (terminal.py:441â€“461) and models from `rt.model_registry.all().values()` (terminal.py:464â€“497). Both registries are live AMI objects attached to the runtime. âœ… Operational.
- **Temporary selection:** `SelectionManager.active_selection(trace_id)` checks temporary entries first (selection_manager.py:64â€“66). The orchestrator passes `trace_id` to `resolve_once` (orchestrator.py:389â€“396). However, the ModelPanel UI has **no control to set a temporary selection** â€” only local/cloud mode checkboxes. Temporary selection exists in the API but has no UI entry point in the panel. â†’ PARTIALLY_INTEGRATED (API present, UI missing).
- **Session selection:** `SelectionManager._state.session` (memory only). The ModelPanel has no control to set/view a session selection. â†’ PARTIALLY_INTEGRATED (API present, UI missing).
- **Persistent selection:** `SelectionManager._state.persistent` (stored in `ami_state.json`). The ModelPanel has no control to set/view a persistent selection. `SelectionManager.load_from_snapshot` is called in `build_runtime` (runtime.py:677â€“678) if `previous_selection` has a `snapshot()` method. â†’ PARTIALLY_INTEGRATED (persisted at build, UI missing).
- **Selection precedence:** `active_selection` implements temporary > session > persistent > None (selection_manager.py:67â€“76). Documented in docstring (line 8). âœ… Operational at API level.
- **Persistent state loading/saving:** `ami_state.load()` at `_build_ami_components` line 667; `SelectionManager.load_from_snapshot` at runtime.py:677â€“678. No explicit "save" UI in ModelPanel; persistence happens via `ami_state` load at build time. â†’ PARTIALLY_INTEGRATED.
- **UI-to-AMI communication:** ModelPanel `_on_local_only`/`_on_cloud_only` call `sm.set_local_only`/`sm.set_cloud_only` (terminal.py 527â€“537), which set `SelectionManager._local_only`/`_cloud_only`. These are read by `RoutingIntelligence.resolve_once` via `resolve_mode`. So UI toggles do reach routing. âœ… Operational for local/cloud mode.

**Verdict for Model Management UI:** PARTIALLY_INTEGRATED â€” the panel exists, is constructed, displays live AMI data, and the local/cloud toggles affect routing. But temporary/session/persistent selection controls are absent from the UI, and the panel only populates on explicit "Model" nav click.

### C. Memory

Memory is built in `build_runtime` (runtime.py:788â€“811) via `build_memory_provider` (default JSON store) and attached as `runtime.memory`. The orchestrator uses it in `_recall` (orchestrator.py:1147) and `_memory_decision` (orchestrator.py:1701).

| Aspect | File/location | Normal launcher reachable? | Instantiated? | User-accessible? | Status |
|---|---|---|---|---|---|
| Memory search/recall | `Orchestrator._recall` (orchestrator.py:1147), `memory.search` | Yes | Yes (`runtime.memory`) | Via `/memory`, `/recall` commands in terminal | FULLY_INTEGRATED |
| Memory write/remember | `Orchestrator._memory_decision` (orchestrator.py:1701), `json_store.remember` | Yes | Yes | Via durable facts / explicit memory intent in chat | FULLY_INTEGRATED |
| Memory access isolation | `memory/access.py` + `json_store` context filtering | Yes | Yes | Via session-scoped writes (`_memory_context`, orchestrator.py:1112) | FULLY_INTEGRATED |
| Memory integration with orchestrator | `orchestrator.py` `_memory_decision` called at line 382 | Yes | Yes | Via every `run()` | FULLY_INTEGRATED |
| Streaming memory handling | `assistant.py:stream()` calls `memory.context_block` (line 661) and `store_turn` (line 1173) | Yes | Yes | Via stream path | FULLY_INTEGRATED |
| `/memory` command | `window.py:show_all_conversations` (line 461) | Yes | Yes | Via terminal `/memory` command | FULLY_INTEGRATED |

**Verdict for Memory:** FULLY_INTEGRATED through the normal launcher. Memory is constructed by `build_runtime`, wired into the orchestrator's recall/decision, and exposed via terminal commands.

### D. Voice and audio

| Component | File | Normal launcher imports? | Instantiated? | User-accessible? | Status |
|---|---|---|---|---|---|
| `AudioCoordinator` | `audio_coordinator.py` | **No** â€” only `window_neon.py:21` | No | No | ALTERNATIVE_DESKTOP_ONLY |
| `AudioEngine` | `audio_engine.py` | **No** â€” only `window_neon.py:212` | No | No | ALTERNATIVE_DESKTOP_ONLY |
| Audio sidecar (`env\audio\python`) | `audio_sidecar.py` + `audio-serve.ps1` | **No** â€” referenced only in `window_neon.py` | No | No | ALTERNATIVE_DESKTOP_ONLY |
| `SpeechOutput` | `speech_output.py` | **Yes** (`window.py:14`) | **Yes** (`window.py:75`) | Yes (speaks replies) | FULLY_INTEGRATED |
| TTS sidecar (`env\tts\python`) | `tts-serve.ps1` | Referenced in `window.py:112` and `window_neon.py:244` | **No** â€” `tts-serve.ps1` is MISSING | Graceful defer | IMPLEMENTED_BUT_DISCONNECTED |
| `voice.py` (whisper STT) | `voice.py` | Referenced in `window.py:21` (`import alan.voice`) | Not constructed in `window.py` | No | PARTIALLY_INTEGRATED |

**Verdict for Voice/Audio:** `SpeechOutput` is fully integrated in the normal launcher. `AudioCoordinator`/`AudioEngine`/audio sidecar are **alternative-desktop-only** (neon window). The TTS sidecar script is missing (`tts-serve.ps1` does not exist â€” verified), so TTS gracefully defers even in the normal launcher.

### E. Other recent desktop integrations in `window_neon.py` only

Features implemented only in the alternative neon desktop:
- Local HTTP server (`_start_http_server`, window_neon.py:147) serving `/api/model`, `/api/memory`, `/api/providers`, `/api/voice/*`, `/api/save_memory` (neon_server.py:608â€“1174)
- `QWebEngineView` central widget (window_neon.py:57)
- System tray (`QSystemTrayIcon`, window_neon.py:84)
- `AudioCoordinator` + `AudioEngine` + `audio_engine.start()` (window_neon.py:211â€“219)
- Audio sidecar launch (`_start_audio_sidecar`, window_neon.py:308)
- TTS sidecar launch (`_start_tts_sidecar`, window_neon.py:236)
- Whisper voice sidecar lazy-start (neon_server.py listen endpoint)
- Scheduler/telegram event â†’ tray notification subscription (window_neon.py:107â€“132)

None of these are reachable through `run_desktop.py`/`window.py`.

---

## Phase 3 â€” Runtime dependency tracing

Tracing from the real launcher, feature by feature:

```
Alan.cmd (bare launch)
  â””â”€ .venv\Scripts\python.exe run_desktop.py
        â””â”€ alan.desktop.main.main()
              â”œâ”€ QApplication
              â”œâ”€ alan.desktop.window.AlanDesktopWindow
              â”‚     â”œâ”€ TerminalWidget
              â”‚     â”‚     â”œâ”€ ModelPanel (constructed, hidden, populated on "Model" click)
              â”‚     â”‚     â”‚     â”œâ”€ reads runtime.selection_manager, provider_registry, model_registry
              â”‚     â”‚     â”‚     â”œâ”€ _on_local_only/_on_cloud_only â†’ selection_manager.set_local_only/set_cloud_only
              â”‚     â”‚     â”‚     â””â”€ affects RoutingIntelligence.resolve_once via resolve_mode
              â”‚     â”‚     â””â”€ sidebar "Model" click â†’ _select_page("Model") â†’ model_panel.refresh()
              â”‚     â”œâ”€ SpeechOutput (speaks replies; TTS sidecar missing â†’ graceful defer)
              â”‚     â””â”€ init_alan() â†’ Alan(confirmer=...)
              â”‚           â””â”€ build_runtime() [the single composition root]
              â”‚                 â”œâ”€ Orchestrator
              â”‚                 â”‚     â”œâ”€ routing = RoutingIntelligence (AMI) â† line 716
              â”‚                 â”‚     â”œâ”€ router = ModelRouter â† line 717
              â”‚                 â”‚     â”œâ”€ _recall / _memory_decision â†’ runtime.memory
              â”‚                 â”‚     â””â”€ requires_capability, plan, execute
              â”‚                 â”œâ”€ ModelRouter + provider_registry + model_registry â† lines 710â€“712
              â”‚                 â”œâ”€ SelectionManager â† used by ModelPanel toggles
              â”‚                 â”œâ”€ CapabilityManager, CostAuthorization
              â”‚                 â”œâ”€ MemoryProvider (JSON store default)
              â”‚                 â””â”€ AMI attached to runtime â† line 1124
```

### Per-feature integration determination

| Question | Evidence | Answer |
|---|---|---|
| Does the launched window construct ModelPanel? | `window.py:20` imports `TerminalWidget`; `TerminalWidget.__init__` line 565 constructs `ModelPanel`; line 663 adds it to layout | **Yes** |
| Does the panel use the same AMI SelectionManager as the request router? | ModelPanel reads `rt.selection_manager` (terminal.py:434); router's `RoutingIntelligence` uses same `selection_manager` (routing_intelligence.py:48, 68); both attached to same runtime at line 1124 | **Yes â€” same instance** |
| Does model selection actually affect subsequent inference? | `ModelPanel._on_local_only`/`_on_cloud_only` set selection_manager flags (terminal.py:527â€“537); `RoutingIntelligence.resolve_once` reads `resolve_prefer`/`resolve_mode` (routing_intelligence.py:68â€“69) and filters candidates accordingly | **Yes â€” for local/cloud mode** |
| Is the orchestrator AMI-integrated? | `build_runtime` sets `orchestrator.routing = routing_intelligence` (runtime.py:716); `Orchestrator.run` calls `self.routing.resolve_once(...)` (orchestrator.py:389â€“396) | **Yes** |
| Does the normal launcher use the same memory/voice systems tested elsewhere? | Memory: `build_runtime` builds `runtime.memory` (runtime.py:788â€“811), used by orchestrator `_recall`/`_memory_decision` â€” same as tests. Voice: `SpeechOutput` constructed (window.py:75), delegates to `voice.say()` â€” same module as CLI/tests; TTS sidecar missing â†’ defer. | **Memory: Yes. Voice (SpeechOutput): Yes. TTS sidecar: No (missing script).** |

---

## Phase 4 â€” Compare `window.py` vs `window_neon.py`

| Aspect | `window.py` (normal launcher) | `window_neon.py` (alternative/orphaned) |
|---|---|---|
| Entry point | `run_desktop.py` â†’ `main.py` â†’ `AlanDesktopWindow` | `run_desktop_neon.py` (nothing imports it) |
| UI technology | PySide6 `QMainWindow` + terminal widgets | PySide6 `QMainWindow` + `QWebEngineView` + local HTTP server |
| Central widget | `TerminalWidget` | `QWebEngineView` loading `http://127.0.0.1:8767/` |
| HTTP server | None | `neon_server.py` on port 8767 |
| System tray | No | Yes (`QSystemTrayIcon`) |
| AudioCoordinator / AudioEngine | No | Yes (constructed + `audio_engine.start()`) |
| Audio sidecar (`env\audio\python`) | No | Yes (`_start_audio_sidecar`) |
| TTS sidecar (`env\tts\python`) | Referenced (`_start_tts_sidecar`) but script missing | Referenced but script missing |
| SpeechOutput | Yes | Yes |
| ModelPanel | Yes (`terminal.py`) | No |
| `/api/*` endpoints | No | Yes (`/api/model`, `/api/memory`, `/api/providers`, `/api/voice/*`, `/api/save_memory`) |
| Whisper voice sidecar | No | Yes (lazy-start on mic click) |
| AMI runtime (`build_runtime`) | Yes â€” same composition root | Yes â€” same composition root |
| Memory | Yes (`runtime.memory`) | Yes (`runtime.memory`) |
| ModelPanel local/cloud toggles â†’ routing | Yes | N/A (no panel) |

**Shared:** Both construct `Alan()` â†’ `build_runtime()`, so both share the AMI-integrated orchestrator, router, registries, selection manager, cost authorization, memory provider, scheduler, and telegram. Both construct `SpeechOutput`. The divergence is purely in the UI shell and voice/audio sidecar management.

**Older/newer/incomplete:** Cannot be determined from static inspection alone â€” no version metadata or git dates reliably indicate which is newer. `window_neon.py` has more voice/audio infrastructure (sidecars, HTTP server, tray) but is not reachable from any launcher. `window.py` is the one actually launched by `Alan.cmd`. Neither is marked deprecated.

**Duplicate implementations:** Two `AlanDesktopWindow` classes exist (`window.py` PySide6 and `window_tk.py` tkinter), plus `AlanNeonWindow`. The normal launcher uses the PySide6 `window.py` version.

---

## Phase 6 â€” Final report

### 6.1 Actual launcher architecture

```
Alan.cmd â†’ .venv\Scripts\python.exe â†’ run_desktop.py â†’ alan.desktop.main.main()
   â†’ AlanDesktopWindow (window.py, PySide6 QMainWindow terminal UI)
   â†’ TerminalWidget â†’ ModelPanel (AMI Model Management UI)
   â†’ Alan() â†’ build_runtime() [single composition root]
   â†’ AMI-integrated Orchestrator (routing=RoutingIntelligence)
   â†’ ModelRouter + provider_registry + model_registry + SelectionManager
   â†’ MemoryProvider (JSON store), SpeechOutput, TTS sidecar (graceful defer)
```

### 6.2 Alternative desktop architecture

`run_desktop_neon.py` â†’ `AlanNeonWindow` (`window_neon.py`) â€” PySide6 + QWebEngineView + local HTTP server on port 8767 + AudioCoordinator/AudioEngine + audio sidecar + TTS sidecar + system tray. **Nothing in the tracked tree launches this.** It shares the same `build_runtime` AMI root but adds voice/audio sidecar management and WebEngine UI not present in the normal launcher.

### 6.3 Dependency/import diagrams

See Phase 1 (section 1.7) and Phase 3 diagrams above.

### 6.4 Feature integration matrix

See Phase 2 & 5 matrix above.

### 6.5 Exact implementation locations

- Launcher: `Alan.cmd` (root), `run_desktop.py` (root), `run_desktop_neon.py` (root, orphaned)
- Main window: `src/alan/desktop/main.py`, `src/alan/desktop/window.py`
- Alternative window: `src/alan/desktop/window_neon.py`
- Tk window: `src/alan/desktop/window_tk.py`
- Terminal + ModelPanel: `src/alan/desktop/terminal.py` (ModelPanel at line 334)
- Neon HTTP API: `src/alan/desktop/neon_server.py`
- AMI models: `src/alan/models/{provider_registry,model_registry,capability_manager,selection_manager,cost_authorization,routing_intelligence,model_knowledge,performance_learner,ami_state}.py`
- Orchestrator: `src/alan/core/orchestrator.py`
- Runtime: `src/alan/runtime.py`
- Assistant: `src/alan/assistant.py`
- Audio: `src/alan/audio_coordinator.py`, `src/alan/audio_engine.py`, `src/alan/audio_sidecar.py`
- Voice/TTS: `src/alan/voice.py`, `src/alan/speech_output.py`

### 6.6 Disconnected or unreachable features

- `run_desktop_neon.py` / `AlanNeonWindow` â€” not imported by any launcher, script, or test in the tracked tree.
- `window_tk.py` tkinter window â€” not imported by any launcher.
- TTS sidecar script `scripts/tts-serve.ps1` â€” missing (verified absent), so TTS gracefully defers in both windows.
- `AudioCoordinator`/`AudioEngine`/audio sidecar â€” only constructed in `window_neon.py`, not in the normal launcher.
- `ModelIntentResolver` â€” `OrchestratorConfig.model_intent_resolver=None` (runtime.py:1021); not instantiated.
- Temporary/session/persistent selection UI controls â€” exist in `SelectionManager` API but no UI entry point in `ModelPanel`.

### 6.7 Missing integration points

- ModelPanel has no UI control to set temporary/session/persistent model selections (API exists in `SelectionManager`, UI does not).
- `ModelIntentResolver` is not wired (`None`).
- No visual confirmation of window appearance possible in this headless environment (process runs but GUI not inspected).

### 6.8 Conflicts or duplicate implementations

- Two `AlanDesktopWindow` classes: `window.py` (PySide6, normal launcher) and `window_tk.py` (tkinter, unused).
- `ModelPanel` exists only in `window.py` path; `window_neon.py` exposes model/memory/provider data via HTTP endpoints instead â€” two different UI surfaces for the same AMI data.
- TTS sidecar referenced in both `window.py` and `window_neon.py` but the script is missing in both cases.

### 6.9 Overall verdict

**The recently implemented features (AMI, ModelPanel, memory, model selection) are real and are integrated into the desktop application actually launched by `Alan.cmd`.** They share the `build_runtime()` composition root, so the AMI orchestrator, registries, selection manager, and memory provider used by the desktop are the same instances used by tests and the CLI. The ModelPanel is constructed, added to the layout, and its local/cloud toggles reach routing. Memory is fully wired through the orchestrator.

**However,** the normal launcher does **not** include the voice/audio sidecar infrastructure (`AudioCoordinator`, `AudioEngine`, audio sidecar, whisper sidecar) that exists only in the orphaned `window_neon.py`. The TTS sidecar script is missing. The neon WebEngine UI (`run_desktop_neon.py`) is not launched by anything. Some `SelectionManager` scopes (temporary/session/persistent) lack UI controls in ModelPanel.

No source files were modified during this audit. The report is strictly evidence-based.

