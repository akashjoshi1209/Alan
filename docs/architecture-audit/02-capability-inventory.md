# Alan — Capability Inventory

## Intelligence

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **LLM Reasoning** | Core chat, planning, tool use | `src/alan/llm/`, `src/alan/models/router.py` | Production-ready | Provider configs (openai-compatible endpoints) |
| **Heuristic Planning** | Convert user request to step-by-step plan | `src/alan/core/planner.py` | Production-ready | None (internal) |
| **Model Routing** | Select/LLM failover between providers | `src/alan/models/router.py` | Production-ready | Known providers (openai, ollama, etc.) |
| **Lessons Learned** | Remember what worked/failed for recurring tasks | `src/alan/lessons.py` | Production-ready | Orchestrator, memory provider |

## Communication

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Voice Input** | Speech-to-text via sidecar | `src/alan/voice.py`, `src/whisper_recorder.py` | Production-ready (with sidecar) | whisper-flow sidecar, PyAudio |
| **Voice Output** | Text-to-speech via sidecar | `src/alan/voice.py`, `src/tts_server.py` | Production-ready (Piper default) | Piper TTS, OmniVoice (optional) |
| **Web Search** | Search internet for information | `src/alan/tools/internet.py` | Production-ready | Internet access |
| **Youtube API** | YouTube search and metadata | `src/alan/tools/youtube_api.py` | Production-ready | API keys (optional) |

## Perception

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Browser Automation** | Control browser for web tasks | `src/alan/tools/browser/` | Experimental | Playwright, sidecar pattern |
| **Screen/Vision** | Image/screen understanding | Not explicitly implemented | Missing | Would require multimodal LLM |

## Memory

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Session Memory** | Per-session transient memory | `src/alan/memory/providers/json_store.py` | Production-ready | JSON files in SESSION_DIR |
| **Long-term Memory** | Persistent across sessions | `src/alan/memory/providers/local_store.py` | Production-ready | SQLite/JSON in DATA_DIR |
| **Cognee Integration** | External knowledge graph | `src/alan/memory/providers/cognee_provider.py` | Experimental | Cognee service |
| **mem0 Integration** | Third-party memory layer | `src/alan/memory/providers/mem0_provider.py` | Experimental | mem0 package |
| **Memory Observer** | Event-bus scoped memory recording | `src/alan/memory/observer.py` | Production-ready | Event bus |
| **Relevance Scoring** | Judge importance of memory items | `src/alan/memory/relevance.py` | Production-ready | Similarity embeddings |

## Tool & Plugin System

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Tool Registry** | Discover and invoke capabilities | `src/alan/tools/registry.py` | Production-ready | Individual tool implementations |
| **Standard Tools** | Common operations (edit, test, knowledge) | `src/alan/tools/standard.py` | Production-ready | filesystem access |
| **Browser Tools** | Web automation, extraction | `src/alan/tools/browser/` | Experimental | Playwright |
| **Coding Tools** | Code edit, test execution | `src/alan/tools/coding.py` | Production-ready | filesystem, python |
| **Execution Tools** | Run commands locally | `src/alan/tools/execution.py` | Production-ready | subprocess |
| **Knowledge Tools** | Search, ingest, retrieve knowledge | `src/alan/tools/knowledge.py` | Production-ready | Memory provider |
| **Music Tools** | Audio playback and analysis | `src/alan/tools/music.py` | Production-ready | pygame/optional deps |
| **Vibecoder Tools** | AI-assisted coding projects | `src/alan/tools/vibecoder.py` | Experimental | LLM, git |
| **Schedule Tools** | Calendar, appointment management | `src/alan/tools/schedule.py` | Experimental | Google Calendar/ Outlook |
| **Internet Tools** | Web searches, API calls | `src/alan/tools/internet.py` | Production-ready | Internet access |

## Background Processes & Queues

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Scheduler** | Run tasks at specified times | `src/alan/core/scheduler.py` | Production-ready | Cron-like scheduling |
| **Approval Queue** | Manage pending capability requests | `src/alan/permissions/queue.py` | Production-ready | Permission gate |
| **Telegram Bridge** | Remote messaging via Telegram | `src/alan/telegram.py` | Experimental | Telegram bot token |

## Voice Input & Output

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Whisper-Flow ASR** | Speech recognition (push-to-talk) | `src/alan/voice.py` + sidecar | Production-ready | whisper-flow sidecar, env/whisper/python |
| **Piper TTS** | Lightweight text-to-speech | `src/tts_server_piper.py` | Production-ready | 150 MB model, CPU-fast |
| **OmniVoice TTS** | Multilingual, higher-quality TTS | `src/tts_server.py` | Production-ready (optional) | ~2.5 GB, GPU-class preferred |
| **Voice Protocol** | Wire protocol for sidecar communication | `src/alan/voice.py` | Production-ready | Version 1 protocol |

## Sidecar Architecture

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Whisper-Sidecar** | ASR in isolated Python env | `env/whisper/python/`, `src/whisper_recorder.py` | Production-ready | PyAudio, websocket client |
| **TTS-Sidecar** | TTS in isolated Python env | `env/tts/python/`, `src/tts_server.py` | Production-ready | Piper (default), OmniVoice |
| **Sidecar Protocol** | Versioned communication protocol | `src/alan/voice.py` | Production-ready | PROTOCOL_VERSION = 1, TTS_PROTOCOL_VERSION = 1 |

## Configuration & Environment

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Settings Management** | User preferences, API keys | `src/alan/config.py` | Production-ready | .env file, TOML settings |
| **Path Resolution** | HOME, DATA_DIR, MODELS_DIR, etc. | `src/alan/config.py` | Production-ready | ALAN_HOME env var |
| **Provider Configuration** | LLM endpoint settings | `src/alan/config.py` | Production-ready | PROVIDER_NAMES |

## Logging, Monitoring & Error Handling

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **JSONL Trace** | Complete event logging | `src/alan/core/events.py` | Production-ready | EventBus |
| **AgentResult** | Success/failure with reason | Throughout orchestrator | Production-ready | Interfaces/types.py |
| **Lessons Store** | Recover from past failures | `src/alan/lessons.py` | Production-ready | Memory provider |
| **Error Recovery** | Plan degradation on failure | Orchestrator design | Production-ready | None (intrinsic) |

## Tests & Development Infrastructure

| Capability | Purpose | Implementation | Status | Dependencies |
|------------|---------|----------------|--------|-------------|
| **Unit Tests** | Test individual components | Test files throughout | Production-ready | pytest |
| **Integration Tests** | Test end-to-end flows | Limited | Partial | Full Alan runtime |
| **CLI Tests** | Test command-line behavior | `tests/` directory | Production-ready | pytest, typer |

---

## Known Limitations & Gaps

| Area | Limitation | Impact |
|------|------------|--------|
| **Voice Quality** | Piper TTS: basic, not natural-sounding | User experience |
| **OmniVoice Dependency** | Requires ~2.5 GB model, GPU preferred | Hardware requirements |
| **Multilingual Voice** | No language selection for TTS/ASR | Limited to English primarily |
| **Vision/Vision-LLM** | No screen/image understanding capability | Missing modality |
| **Large-Scale Memory** | No vector search by default (cognee/mem0 optional) | Scalability |
| **Plugin Ecosystem** | No formal plugin system beyond registered tools | Extensibility limit |
| **Computer Control** | Limited browser automation; no OS-level control | Automation gap |
| **Real-time Voice** | No low-latency real-time conversation pipeline | Chat vs voice mismatch |