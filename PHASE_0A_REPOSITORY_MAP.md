# PHASE_0A — REPOSITORY MAP (READ-ONLY AUDIT)

**Status:** Complete — verified against source code  
**Date:** 2026-11-20  
**Classification:** INFORMATIONAL  
**Restriction:** READ-ONLY. No source modified.

---

## 1. Application Entry Points

| Entry Point | Path | Purpose | Status |
|---|---|---|---|
| `Alan.cmd` | `C:\work\Alan\Alan.cmd` | Windows batch launcher. Sets `ALAN_HOME`, `PYTHONPATH`, `OLLAMA_HOST`, `OLLAMA_MODELS`. If arg == `voice`, routes to `scripts\run.ps1`. Bare launch opens desktop UI (`run_desktop.py`). Any other arg runs `python -m alan`. | Existing |
| `run_desktop.py` | `C:\work\Alan\run_desktop.py` | Minimal launcher inserting `src/` on `sys.path`, then calls `alan.desktop.main.main`. | Existing |
| `run_desktop_neon.py` | `C:\work\Alan\run_desktop_neon.py` | Neon web UI launcher. Sets up rotating file logging under `data/logs/alan-desktop.log`, builds `QApplication`, loads PySide6 `QWebEngineView`, constructs `AlanNeonWindow`, loads `http://127.0.0.1:8767/`. | Existing |
| `run_desktop_tk.py` | `C:\work\Alan\run_desktop_tk.py` | Tkinter-style GUI launcher. Calls `alan.desktop.main_tk.main`. | Existing |
| `python -m alan` | `src\alan\__main__.py` | CLI entry point. | Existing |

**Shortcut target (verified):** `C:\Users\joshi\OneDrive\Desktop\Alan.lnk` → `C:\work\Alan\.venv\Scripts\python.exe` with args `C:\work\Alan\run_desktop_neon.py`, workdir `C:\work\Alan`. The neon UI is the active daily-driver desktop.

---

## 2. Core Architecture

```
Composition root:
  alan/runtime.py:build_runtime()
    -> EventBus (core/events.py)
    -> PermissionGate (permissions/gate.py)
    -> MemoryProvider (memory/providers/*)
    -> ToolRegistry (tools/registry.py)
    -> ModelRouter (models/router.py)
    -> Orchestrator (core/orchestrator.py)
    -> Agents (agents/standard.py)
    -> ApprovalQueue, Scheduler, TelegramBridge
```

**`AlanRuntime`** (`src\alan\runtime.py:60`): Dataclass holding settings, bus, gate, registry, router, orchestrator, memory, observer, execution, coding, browser, cua, multica, vision, internet, knowledge, approvals, scheduler, telegram, plus closeables list for shutdown.

**`build_runtime()`** (`runtime.py:514`): Single composition root. Builds bus → gate → router → memory → tools → orchestrator → scheduler/telegram. Never starts background threads here (scheduler started by chat session only).

**`Orchestrator.run()`** (`src\alan\core\orchestrator.py:303`): The single request lifecycle: REQUEST_STARTED → recall → plan → route model → execute steps → memory decision → answer → REQUEST_FINISHED.

**EventBus** (`src\alan\core\events.py`): Pub/sub with trace logging via `JsonlTrace`. Events include REQUEST_STARTED, PLAN_CREATED, MODEL_ROUTED, TOOL_FINISHED, MEMORY_DECIDED, REQUEST_FINISHED, PERMISSION_REQUESTED/GRANTED/DENIED, LESSON_RECORDED, etc.

---

## 3. Directory Structure (source)

```
C:\work\Alan\
  Alan.cmd                        # Batch launcher
  run_desktop.py                  # Desktop UI launcher (tk via main)
  run_desktop_neon.py             # Neon web UI launcher (PySide6 + QWebEngineView)
  run_desktop_tk.py               # Tkinter desktop launcher
  config\settings.toml            # All configuration (providers, voice, camera, vision, etc.)
  config\.env                     # API keys (dotenv)
  config\custom_providers.json    # Custom provider entries
  data\                           # Runtime data (logs, sessions, memory, knowledge, tts, etc.)
  models\                         # GGUF model files
  src\
    alan\
      __main__.py                 # CLI entry (python -m alan)
      assistant.py                # Alan conversational assistant (ask/stream, turn ownership)
      cli.py                      # Command-line interface (chat, voice, /commands)
      config.py                   # Settings dataclasses + load_settings()
      voice.py                    # Voice orchestration (listen/say/ready/describe)
      speech_output.py            # TTS queue/priority/interrupt/health
      runtime.py                  # Composition root (build_runtime)
      sidecars.py                 # Sidecar lifecycle (ensure_detached for Ollama)
      supervisor.py               # Process supervision
      models\
        router.py                 # ModelRouter (routing, circuit breaker, failover, stream)
        manager.py                # Model catalogue (GGUF pull/list/active/use)
      core\
        orchestrator.py           # Orchestrator (single request pipeline)
        planner.py                # HeuristicPlanner, ModelPlanner, Plan/Step
        events.py                 # EventBus, Events, JsonlTrace
        scheduler.py              # Background task loop
        daemon.py                 # Always-on daemon (Phase 2)
        effects.py                # Effect system
        lessons.py                # LessonStore (failure/success learning)
        atomic.py                 # Atomic file writes
        probecache.py             # Probe caching
        runs.py                   # Run tracking
        timeline.py               # Event timeline
      interfaces\
        model.py                  # ModelProvider, ModelCategory, as_model_provider
        memory.py                 # MemoryProvider interface
        capabilities.py           # BrowserProvider interface
        agent_runtime.py          # Agent/AgentContext/AgentRuntime interfaces
        types.py                  # RiskLevel, PermissionDecision, MemoryItem, ToolSpec, etc.
      memory\
        access.py                 # MemoryAccessContext, scopes
        observer.py               # MemoryObserver (records tool/tool results to memory)
        relevance.py              # Relevance gating
        providers\                # cognee_provider, json_store, local_store, mem0_provider
      knowledge\                  # chunker, embeddings, ingest, loaders, retrieve, store
      llm\
        base.py                   # Provider base, build_provider
        cloud.py                  # OpenAI-compatible cloud providers
        local.py                  # Ollama local provider
      tools\
        registry.py               # ToolRegistry (registration, invoke, gate)
        standard.py               # Standard tools (filesystem, shell, memory, system, web)
        vision.py                 # VisionTools (camera.capture_frame, vision.analyze)
        cua.py                    # CUATools (computer use)
        browser\sidecar.py        # SidecarBrowser
        cua.py                    # CUA tool implementation
        execution.py              # LocalExecution
        coding.py                 # LocalCoding
        multica.py                # MulticaTools
        music.py                  # MusicTools
        opening.py                # URL/file opening
        schedule.py               # ScheduleTools
        vibecoder.py              # VibecoderTools
        internet.py               # Internet (Exa + Jina Reader)
        knowledge.py              # KnowledgeTools
        youtube_api.py            # YouTube API
      permissions\
        gate.py                   # PermissionGate (ceiling, policies, rules, guards)
        guards.py                 # GuardSet (monotonic deny guards)
        rules.py                  # RuleSet (operator allow/ask/block)
        queue.py                  # ApprovalQueue
      agents\
        standard.py               # standard_agents (coding agent, etc.)
      desktop\
        main.py                   # Desktop main (tk)
        main_tk.py                # Tk main
        window.py                 # AlanWindow (tk desktop)
        window_neon.py            # AlanNeonWindow (neon web UI, PySide6)
        window_tk.py              # AlanWindowTk
        neon_server.py            # ThreadingHTTPServer on port 8767, REST API
        approvals.py              # ApprovalBridge (Qt dialog confirmations)
        confirmer.py              # Confirmer
        confirmer_tk.py           # Tk confirmer
        bridge.py                 # Bridge
        credentials.py            # Provider credential setup
        terminal.py               # Terminal
        resources\neon\index.html # Neon UI frontend (HTML/CSS/JS)
      camera\
        manager.py                # CameraManager (DirectShow, Iriun Webcam auto-detect)
      vision\
        engine.py                 # VisionEngine (on-demand + continuous awareness)
      ecc\                        # ECC integration (catalog, devtools, paths, tools)
      plugins.py                  # Plugin registration
      proactive.py                # Proactive suggestions
      telegram.py                 # TelegramBridge
      theme.py                    # Theme
  vendor\
    whisper-flow\                 # whisper-flow STT sidecar (git-ignored)
      whisperflow\models\
        tiny.en.pt                # 75 MB whisper model (existing)
        small.pt                  # 460 MB whisper model (existing)
    OmniVoice\                    # OmniVoice TTS (git-ignored)
  env\
    python\                       # Main Python environment
    whisper\python\               # Whisper sidecar interpreter (has PyAudio, websocket-client)
    tts\python\                   # TTS sidecar interpreter
    ollama\                       # Ollama binary
  scripts\                        # PowerShell serve scripts (tts-serve.ps1 exists; whisper-serve.ps1 MISSING)
  tests\                          # Test suite
  requirements.txt                # Python dependencies
```

---

## 4. Configuration Schema (`config.py` dataclasses)

| Section | Class | Key Fields Relevant to Voice | Default |
|---|---|---|---|
| `[voice]` | `VoiceSettings` | `enabled`, `base_url`, `model`, `device`, `threshold`, `silence_ms`, `max_seconds`, `tts_enabled`, `tts_base_url`, `tts_play`, `tts_timeout` | enabled=False, device=-1, tts_enabled=True |
| `[camera]` | `CameraSettings` | `enabled`, `camera_index`, `width`, `height`, `fps` | enabled=True, 1280x720@15 |
| `[vision]` | `VisionSettings` | `enabled`, `prefer_model`, `sample_interval_seconds` | enabled=True |
| `[ollama]` | `ProviderSettings` | `model`, `base_url`, `priority`, `num_ctx`, `keep_alive` | qwen3.5:4b, :11434, priority=0 |
| `[permissions]` | `PermissionSettings` | `ceiling`, `auto_confirm`, `local_only`, `deny`, `rules` | ceiling=privileged, local_only=True |
| `[alan]` | `Settings` | `provider`, `system_prompt`, `temperature`, `max_tokens` | provider=auto, temp=0.7, max=1000 |

**`settings.toml` (verified on disk):** `[voice] enabled = true, model = "tiny.en.pt", device = 8, tts_enabled = true, tts_play = true`. This was modified during this session but is verified present.

---

## 5. Key Design Constraints Documented in Source

- **ADR-003**: Sidecars run in separate environments, never import Alan (`._pth` stripping). Ports: cognee 8012, browser 8022, Ollama 11435, whisper 8181, TTS 8182, neon UI 8767.
- **Turn ownership**: `Alan._turn_cond` (`assistant.py:134`) — reentrant Condition with owner tracking, prevents concurrent turns.
- **Speech output is decoration**: `voice.py:26` — `say()` never raises, failures cost only the sound.
- **No duplicate assistant**: Orchestrator is the single intelligence layer; all surfaces route through `build_runtime()`.
