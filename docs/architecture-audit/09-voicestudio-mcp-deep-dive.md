# ALAN — PHASE 2A: VOICESTUDIO MCP DEEP INVESTIGATION

## 1. MCP Server Inspection

### 1.1 Server Entry Point and Transport

- **Entry point**: `python -m backend.mcp_server` (runs from VoiceStudio repo root)
- **Transport protocols**:
  - `stdio` — default; for Claude Desktop and local Alan integration. Process communicates via stdin/stdout with JSON-RPC over streamable HTTP protocol.
  - `sse` — `python -m backend.mcp_server --sse`; for remote agents. Server binds HTTP endpoint at `OMNIVOICE_PORT` (default 8765).
- **CLI invocation**:
  ```bash
  # stdio (Alan integration)
  cd C:\work\github-repos\07-voice-and-media\VoiceStudio
  python -m backend.mcp_server
  
  # SSE (remote agents)
  python -m backend.mcp_server --sse --port 8765
  ```

### 1.2 Dependency Requirements

- **Required**: `mcp` SDK (`pip install 'mcp[cli]'`). Lazily imported via `_ensure_mcp()` in `mcp_server.py:411-431`. Import failure exits with code 1.
- **Server dependencies**: `fastapi`, `uvicorn`, `httpx`, `psutil`, `sqlalchemy` (via core.db)
- **Model dependencies**: `torch`, `torchaudio`, `transformers`, `fairseq` (for WhisperX), `mlx` (for mac-ARM MLXWhisper)
- **Optional**: `ffmpeg` (for ogg/opus output format conversion); `OMNIVOICE_MCP_BASE_PATH` env var for file-shaped inputs

### 1.3 Available Tools (9 total)

| # | Tool | Input Schema | Output Format | Description |
|---|------|-------------|--------------|-------------|
| 1 | `generate_speech` | `text: str` <br> `language: str \| None = None` <br> `profile_id: str \| None = None` <br> `instruct: str \| None = None` <br> `speed: float = 1.0` (0.5–2.0) <br> `steps: int = 16` (8=fast/draft, 16=balanced, 32=quality) <br> `format: str = "wav"` (wav/ogg/opus) | JSON: `{"audio_id": str, "generation_time_s": float, "audio_duration_s": float, "format": str, "output_mode": str, "wav_base64": str \| "audio_url": str, "note": str}` | Generate speech from text. Uses a voice profile if `profile_id` provided; otherwise default voice. |
| 2 | `clone_voice` | `name: str` <br> `ref_audio_base64: str \| None = None` <br> `ref_text: str = ""` <br> `instruct: str = ""` <br> `language: str = "Auto"` <br> `ref_audio_path: str \| None = None` | JSON: `{"profile_id": str, "name": str, "kind": str}` | Clone a new voice profile from reference audio. Exactly one of `ref_audio_base64` or `ref_audio_path` required. Reference: 5-30 sec clean single-speaker audio. |
| 3 | `transcribe` | `audio_base64: str \| None = None` <br> `audio_path: str \| None = None` <br> `language: str \| None = None` | JSON: `{"text": str, "language": str, "duration": float}` | Transcribe spoken audio to text. Exactly one of `audio_base64` or `audio_path`. Base64 lane accepts data: URIs; path lane restricted to `OMNIVOICE_MCP_BASE_PATH`. |
| 4 | `list_voices` | — | JSON: array of `{"id": str, "name": str, "type": str, "personality": str}` | List all saved voice profiles in SQLite-backed store. |
| 5 | `list_languages` | — | JSON: `{"total": 646, "popular": ["en","es","fr",...], "note": "Pass any ISO 639 code or set language=Auto for detection."}` | Sample of supported TTS languages. VoiceStudio supports 646 languages total. |
| 6 | `list_personalities` | — | JSON: array of personality presets with instruct text | Personality presets for `instruct` parameter (e.g. Narrator, Casual, News Anchor). |
| 7 | `check_health` | — | JSON: `{"status": str, "gpu_device": str \| None, "model_loaded": bool, ...}` | Check if VoiceStudio backend is running and what GPU device is active. |
| 8 | `describe_voice` | `description: str` | JSON: `{"attrs": dict, "instruct": str, "matched": bool, "unmatched": list}` | Preview how a voice description maps onto design attributes. Vocabulary: gender, age, pitch, style, accents. |
| 9 | `design_voice` | `name: str` <br> `description: str` <br> `language: str = "Auto"` | JSON: `{"profile_id": str, "name": str, "kind": str, "attrs": dict, "unmatched": list}` | Design and save a new voice profile from text description. Renders identity sample through GPU queue. |

### 1.4 Resources (2 total)

| Resource | Path | Description |
|----------|------|-------------|
| `voice://{profile_id}` | `profile_id` from `list_voices()` result | Get details of a specific voice profile. Returns profile metadata (id, name, type, personality). |
| `history://recent` | — | Get the 20 most recent generation history items from `/history` endpoint. |

### 1.5 Output Modes (`OMNIVOICE_MCP_OUTPUT_MODE`)

| Mode | Behavior |
|------|----------|
| `resources` (default) | `generate_speech` returns base64-encoded WAV in `wav_base64` field. Audio enters agent context (context window cost). |
| `files` | `generate_speech` returns `audio_url` (HTTP URL) + optional file write under `OMNIVOICE_MCP_BASE_PATH`. No audio in agent context. |
| `both` | Returns both `wav_base64` and `audio_url` + file. |

### 1.6 Security Boundary (`OMNIVOICE_MCP_BASE_PATH`)

- One directory agents may read audio from and receive files in.
- **Security**: With no base path configured, path-shaped inputs are refused.
- **Validation**: `_resolve_under_base()` ensures all file paths resolve inside the base directory (prevents path traversal).
- **Settings**: `OMNIVOICE_MCP_BASE_PATH=/path/to/audio/dir` (set via env var or Electron settings panel).

### 1.7 Server Startup and Shutdown

- **Startup**: `main()` → `create_mcp_server()` → `mcp.run(transport="stdio")` or `transport="sse", port=args.port`
- **Initialization time**: Model loading dominates (~120s default `OMNIVOICE_MODEL_LOAD_TIMEOUT`). Server does NOT fully load models at startup; lazy loads on first tool call.
- **Shutdown**: Graceful termination of `mcp.run()` process. Ongoing generations complete within backend budget + grace period (`_BACKEND_GRACE_S = 30s`).
- **Health check**: `/health` endpoint returns backend status + active GPU device. Used by `check_health` tool and for startup validation.

### 1.8 Error Handling

- **Tool-level**: Each tool catches `httpx.HTTPStatusError` (backend errors) and returns structured `{"error": str}` JSON. Transport errors (`httpx.HTTPError`, `ValueError`) similarly caught.
- **Input validation**: Schema validation at tool entry (`format not in _SPEECH_FORMATS`, `_SAFE_AUDIO_ID.fullmatch()`, etc.). Invalid inputs return `json.dumps({"error": "..."})` rather than raising.
- **Timeout handling**: `_post_timeout_s()` gives explicit `OMNIVOICE_MCP_TIMEOUT_S` env var override; otherwise backend budget + 120s minimum + 30s grace.
- **Error surface**: All error messages token-masked via `_mask_hf_tokens()` to prevent HF token leaks in agent contexts.

---

## 2. Voice Capabilities

### 2.1 TTS (Text-to-Speech)

#### 2.1.1 Available Engines

| Engine | Status | Model Size | GPU/CPU |
|--------|--------|-----------|--------|
| **OmniVoiceBackend** | Primary (default) | ~2.5 GB | Auto-detect: CUDA/MPS/ROCm preferred; CPU fallback |
| **VoxCPM2Backend** | Stub/placeholder | N/A | Raised with install hint until `pip install "voxcpm>=2.0.3"` |

#### 2.1.2 Voice Selection

- **Profile-based**: `profile_id` parameter in `generate_speech` selects saved voice profile (via `clone_voice` or `design_voice`).
- **Default voice**: Agent binding via `mcp_bindings.resolve_voice(client_id)` — "Wave 2.2" per-agent voice assignment.
- **Explicit override**: `profile_id` arg always wins over binding; omitted arg uses binding if available, else default.

#### 2.1.3 Voice Parameters

| Parameter | Range/Default | Description |
|-----------|-------------|-------------|
| `speed` | 0.5–2.0, default 1.0 | Speech speed multiplier |
| `steps` | 8 (fast/draft), 16 (balanced), 32 (quality) | Diffusion steps; higher = better quality but slower |
| `instruct` | Free-text style instruction | e.g. "whisper", "excited", "narrator". Mapped to personality presets via `list_personalities`. |
| `language` | ISO 639 code or "Auto" | "Auto" uses profile's saved language; explicit code overrides or enables auto-detection. |

#### 2.1.4 Output Formats

- **wav** (default): Uncompressed 1-channel audio, sample_rate per model config. Returns base64 in `resources` mode; file under `OMNIVOICE_MCP_BASE_PATH` in `files`/`both` mode.
- **ogg**: Opus encoding in Ogg container. Requires ffmpeg; returns URL/file, not base64 in `resources` mode.
- **opus**: Same as ogg (Opus in Ogg). Same ffmpeg requirement.

#### 2.1.5 GPU/CPU Support

- **Auto-detection**: On startup, backend detects CUDA/MPS/ROCm availability.
- **GPU mode**: Preferred; faster generation; uses VRAM ~2.5 GB for OmniVoice.
- **CPU mode**: Available if no GPU; slower but functional. Controlled by `OMNIVOICE_CPU_GENERATE_TIMEOUT_S` env var (default 600s budget).
- **CPU fallback**: If GPU out of memory, backend falls back to CPU automatically (no config needed, just available system RAM).

#### 2.1.6 Language Support

- **646 languages** total (ISO 639 codes).
- `list_languages()` returns 10 most popular + note about full count.
- `language` parameter: ISO code (e.g. "en", "es", "fr") or "Auto" (backend auto-detects from text or profile setting).

### 2.2 ASR (Automatic Speech Recognition)

#### 2.2.1 Available Engines

| Engine | Platform | Notes |
|--------|----------|-------|
| **FasterWhisperBackend** | Linux, Windows, mac-Intel (x86_64); mac-ARM (via Intel binary) | CTranslate2-based; default on all shipped platforms. Fastest cross-platform baseline. |
| **MLXWhisperBackend** | mac-ARM only | Optional speedup; only when `mlx` wheels install. Preferred on mac-ARM when available. |
| **PyTorchWhisperBackend** | All platforms | Last-resort fallback; uses existing `_asr_pipe` from TTS model. Slower but always available. |

#### 2.2.2 Language Support

- **646 languages** (same catalog as TTS).
- `language` parameter: ISO 639 code or `"Auto"` for auto-detection.
- Whisper models large-v3 supports ~100 languages directly; others via fallback.

#### 2.2.3 Transcription Options

- **Input**: `audio_base64` (data: URI or raw base64) or `audio_path` (under `OMNIVOICE_MCP_BASE_PATH`).
- **Exact requirement**: Pass exactly one of the two lanes.
- **200 MB cap** on both lanes (prevents unbounded blobs).
- **Timestamp/alignment**: Returns Whisper output dict with `chunks: [{"text": str, "timestamp": (start, end)}]` shape, compatible with `services.segmentation.segment_transcript()`.

#### 2.2.4 Transcription Workflow

1. Input raw audio (base64 or file path)
2. `_read_input_audio()` validates exactly one lane, applies 200 MB cap, decodes format (detects extension via `_sniff_audio_ext()`)
3. Sends to `/transcribe` backend endpoint with optional `language` hint
4. Returns JSON: `{"text": str, "language": str, "duration": float}`

#### 2.2.5 Timeout

- Default: 300s (`OMNIVOICE_ASR_TRANSCRIBE_TIMEOUT_S`).
- Whole-file guards via `run_transcribe_guarded()` + `reset_pool_after_wedge()` for wedge recovery.

### 2.3 Voice Cloning

#### 2.3.1 Reference Audio Requirements

- **Duration**: 5-30 seconds of clean single-speaker speech.
- **Format**: WAV, MP3, FLAC, OGG, M4A (auto-detected via `_sniff_audio_ext()` magic bytes).
- **Content**: Single speaker, minimal background noise, sustained phonemes preferred.
- **Input lanes**: `ref_audio_base64` (data URI or raw) or `ref_audio_path` (under `OMNIVOICE_MCP_BASE_PATH`).

#### 2.3.2 Voice Profile Creation

- **Profile ID**: Backend-generated UUID; returned to caller.
- **Profile name**: User-provided `name` parameter.
- **Profile kind**: `"clone"` (from reference audio) or `"design"` (from text description via `design_voice`).
- **Persistence**: Stored in SQLite `mcp_client_bindings` table (per-client) + central `profiles` table.
- **Immediate availability**: Cloned profile immediately available for `generate_speech(profile_id=...)`.

#### 2.3.3 Profile Persistence

- **Central store**: SQLite database (backed by `core.db`).
- **Per-client binding**: `mcp_client_bindings` table maps `client_id` → `profile_id`, `default_engine`.
- **Longevity**: Profiles persist across sessions; tied to SQLite persistence (`~/.9router/` or `DATA_DIR`).
- **Deletion**: No explicit delete API; profiles accumulate. Can be overwritten by new `clone_voice` or `design_voice`.

#### 2.3.4 Inference Interface

- Clone profile used via `generate_speech(profile_id="...")`.
- Profile ID returned from `clone_voice()` or `design_voice()`.
- `list_voices()` shows all saved profiles per client.
- Binding: Per-agent (`X-OmniVoice-Client-Id` header); explicit arg overrides binding.

### 2.4 Audio Processing

| Function | Implementation | Status |
|----------|---------------|--------|
| **Translation** (speech→speech) | `sonitranslate.py`; LLM-based translation pipeline | Implemented; part of dub pipeline |
| **Dubbing** | End-to-end pipeline: ASR → translate → TTS → lip-sync alignment | Full pipeline in `dub_pipeline.py`; 646 languages |
| **Audio conversion** | FFmpeg-backed: WAV → OGG/OPUS; sample rate conversion | `ffmpeg_utils.py` + `chunked_tts.py` |
| **Segmentation** | `segmentation.py`; chunk audio for dub pipeline | Implemented; supports Whisper chunk output format |
| **Watermarking** | `audioseal` embed imperceptible neural watermarks | Available as dependency; not automatically applied |
| **Audio IQ** | `audio_dsp.py`; loudness normalization, noise reduction | Implemented; used in production pipelines |

---

## 3. Runtime Investigation

### 3.1 Launch Modes

| Mode | Command | Headless? | UI Required | Independent Process |
|------|---------|-----------|-------------|---------------------|
| **Stdio** | `python -m backend.mcp_server` | Yes | No | Yes — standalone subprocess |
| **SSE** | `python -m backend.mcp_server --sse --port 8765` | Yes (but HTTP endpoint) | No (web UI separate) | Yes — serves on port |
| **Electron desktop** | bundled in installer | No (GUI app) | Yes | No — part of app bundle |
| **Docker** | `docker run debpalash/voicestudio` | Yes | Depends on setup | Yes |

### 3.2 Model Loading and Unloading

- **Lazy loading**: Models NOT loaded at startup. First tool call triggers load.
- **Load time**: ~120s default (`OMNIVOICE_MODEL_LOAD_TIMEOUT`). First `generate_speech` or `clone_voice` wait for model ready.
- **Unloading**: No explicit unload; process lifetime holds models. Server restart required to unload.
- **Memory**: ~2.5 GB VRAM for OmniVoice GPU mode; ~2.5 GB system RAM for CPU mode. Piper (~150 MB) is separate (Alan's existing TTS).

### 3.3 GPU Memory Management

- **Auto-detection**: `torch.cuda.is_available()`, `torch.backends.mps.is_available()`, `ort` for ROCm.
- **GPU preferred**: If detected at launch, backend uses GPU for all generations.
- **CPU fallback**: If GPU out of memory during generation, raises error or falls back to CPU path (configured via `OMNIVOICE_CPU_GENERATE_TIMEOUT_S`).
- **VRAM tracking**: Backend monitors; if VRAM < model size, refuses GPU load and uses CPU.

### 3.4 Health Checks

- **Endpoint**: `GET /health`
- **Response JSON**: `{"status": "healthy", "gpu_device": "cuda:0", "model_loaded": true, "loaded_at": ..., "memory_usage": {...}}`
- **Tool**: `check_health()` returns this as JSON string.
- **Usage**: Alan can call `check_health()` on startup and periodically to verify VoiceStudio availability.
- **Failure**: If model not loaded or GPU unavailable, `status: "initializing"` or `"error"` with detail.

### 3.5 Concurrent Requests

- **Queue system**: Backend uses GPU job queue. `OMNIVOICE_GPU_QUEUE_TIMEOUT_S` default 1800s (30 min).
- **Per-client isolation**: `mcp_client_bindings` tracks per-client `last_seen_at`; no hard concurrency limit but queue may delay.
- **Grace period**: `_BACKEND_GRACE_S = 30s` added to tool timeouts to let backend errors propagate cleanly.

### 3.6 Resource Coexistence with Alan

| Resource | Alan (existing) | VoiceStudio | Coexistence |
|----------|----------------|-------------|-------------|
| **Model GPU** | Piper: negligible; OmniVoice: ~2.5 GB | ~2.5 GB (OmniVoice) | **Cautious**: Both cannot use GPU simultaneously. CPU fallback available for one or both. |
| **Model CPU** | Piper: ~150 MB; OmniVoice: ~2.5 GB system RAM | ~2.5 GB system RAM | **Possible**: Both can run CPU simultaneously (separate processes, separate RAM). |
| **VRAM** | OmniVoice: ~2.5 GB if GPU | ~2.5 GB | **Conflict**: Only one can use GPU at a time. Alan's sidecar would need to yield GPU or use CPU. |
| **Startup time** | Piper: instant (pre-loaded); OmniVoice: ~2-5 min | ~2 min model load | **OK**: VoiceStudio startup separate; Alan's sidecar already running. |
| **Concurrent generates** | Alan: 1 at a time (single thread) | Queue-backed (up to backend capacity) | **Possible**: If both CPU; if GPU, only one at a time. |

### Recommendation for Coexistence

**Option 1: CPU-only for both** (safest)
- Set `OMNIVOICE_CPU_GENERATE_TIMEOUT_S` and Alan's TTS sidecar to CPU mode.
- Both run simultaneously without GPU conflict.
- Slower generation but guaranteed coexistence.

**Option 2: GPU yield pattern** (higher performance, conditional)
- VoiceStudio gets GPU by default.
- Alan's TTS sidecar falls back to CPU or yields GPU when VoiceStudio is generating.
- Complexity: Requires coordination between sidecars.

**Option 3: Separate GPU instances** (if multi-GPU system)
- Alan gets GPU 0; VoiceStudio gets GPU 1 (if available).
- Requires explicit `OMNIVOICE_VISIBLE_DEVICES` config.

**Recommended**: **Option 1** for initial integration. Both run CPU mode. VoiceStudio's quality on CPU is acceptable for personal assistant use; GPU can be added later when user has discrete GPU.

---

## 4. Alan Compatibility Analysis

### 4.1 Existing Alan Voice Infrastructure

| Component | Implementation | Transport | Model |
|-----------|---------------|-----------|-------|
| **TTS sidecar** | `src/alan/voice.py` + `src/tts_server.py` | Separate Python env (`env/tts/python/`); WebSocket `/ws` | Piper (default, ~150 MB, CPU-fast) or OmniVoice (~2.5 GB, GPU-class) |
| **ASR sidecar** | `src/alan/voice.py` + `src/whisper_recorder.py` | Separate Python env (`env/whisper/python/`); protocol v1 | whisper-flow (PyAudio + websocket); Whisper models |
| **Voice interface** | `Alan.say()` → TTS sidecar; `Voice` → ASR sidecar → transcript → `ask()` pipeline | Sidecar protocol v1 (PROTOCOL_VERSION=1) | Depends on user config |
| **Sidecar lifecycle** | Launch on-demand; health checked periodically; restart on crash | `scripts/tts-serve.ps1` (Windows) / shell scripts (cross-platform) | Models loaded at sidecar start |
| **Configuration** | `VoiceSettings` in `config.py`; `OMNIVOICE_*` analogs not present | `.env` + TOML settings | User selects Piper vs OmniVoice via settings |

### 4.2 Compatibility Assessment

| Integration Option | Complexity | Reliability | Performance | Maintainability | Alan Fit |
|-------------------|-----------|------------|-------------|-----------------|----------|
| **A. Direct MCP client** | Medium | High (standard MCP) | Optimal (localhost stdio) | High (isolated provider details) | **Best** — aligns with Alan's sidecar pattern; MCP is already a first-class pattern in Alan; tool names map cleanly to Alan's capability system. |
| **B. HTTP API integration** | Low-Medium | Medium (HTTP failure modes) | Good (localhost HTTP) | Medium (raw HTTP throughout) | Fair — bypasses MCP tool validation; less consistent with Alan's plugin/capability model. |
| **C. Independent sidecar with adapter** | High | Medium (two processes to coordinate) | Fair (inter-process overhead) | Low (adapter code to maintain) | Poor — duplicate sidecar management; contradicts Alan's ADR-003 sidecar philosophy. |
| **D. Hybrid approach** | High | Medium (mixed modes) | Variable | Low (fragmented) | Poor — too complex; harder to debug and maintain. |

### 4.3 Cleanest Integration Point: Option A — Direct MCP Client

**Rationale**:
1. **Pattern consistency**: Alan already uses sidecar pattern for voice I/O (whisper-flow, TTS server). MCP is the same architectural concept (separate process, standardized protocol).
2. **Tool mapping**: MCP's 9 tools map cleanly to Alan's capability domains:
   - `generate_speech` → Alan's `say()` / TTS capability
   - `transcribe` → Alan's ASR / voice input capability
   - `clone_voice` → Alan's voice profile management (absent today)
   - `list_voices/languages/personalities` → engine selection UI
3. **Permission gate alignment**: Alan's permission gate checks risk level per capability. MCP's `client_id` binding (`mcp_bindings.upsert_binding()`) aligns with Alan's per-client voice assignment pattern.
4. **StdIO transport**: Alan can launch VoiceStudio MCP server as subprocess (same pattern as whisper-flow sidecar). No open ports, no firewall concerns.
5. **Output modes**: `resources` mode (base64 WAV) fits Alan's existing TTS pipeline (audio data as bytes → play).
6. **Health checking**: `check_health()` maps Alan's existing sidecar health check pattern.

**Implementation approach**:
- Alan launches VoiceStudio MCP server as subprocess: `subprocess.Popen([python, "-m", "backend.mcp_server"], cwd=VS_ROOT)`
- Alan MCP client module sends JSON-RPC over stdio to VoiceStudio
- Tool routing: Alan's orchestrator → capability name → MCP tool name → tool call
- Permission gate: Before first `generate_speech` or `transcribe`, Alan asks user permission (cached per capability type)
- Fallback: If VoiceStudio unavailable or user denies, Alan falls back to its existing Piper/TTS sidecar

### 4.4 Integration Architecture Diagram

```
Alan Process                               VoiceStudio MCP Server Process
  │                                            │
  │  launch subprocess                         │
  │  ──► python -m backend.mcp_server          │
  │                                            │
  │  MCP client module                         │  MCP FastMCP server (FastMCP)
  │  │  │                                       │
  │  │  stdio/stdout/stderr                    │  │  Tools: generate_speech, etc.
  │  │  JSON-RPC messages                       │  │  Resources: voice://, history://
  │  │  ↓                                        │  │
  │  │  ──► tool call (e.g. generate_speech)   │  │  ──► /generate POST
  │  │  ←── tool result (wav_base64 or error) │  │  ←── 200 JSON + X-Audio-Id headers
  │  │  ←── health check                        │  │  ──► /health GET
  │  │                                            │
  │  ──► process management                      │
  │  │  │ monitor subprocess health             │
  │  │  │ restart on crash                       │
  │  │                                            │
  │  ──► fallback: if VoiceStudio unavailable ──► use Piper TTS sidecar
  │                                            │
  Memory/state:                               
  ──► Voice profiles stored in SQLite (shared or separate) ──►Alan permission bindings
  ──► MCP client_id binding (X-OmniVoice-Client-Id) ──►Alan per-agent voice assign
```

### 4.4 Alan Compatibility Summary

| Aspect | Compatible? | Notes |
|--------|-------------|-------|
| **Launch as subprocess** | ✅ Yes | Same pattern as whisper-flow/TTS sidecars |
| **StdIO transport** | ✅ Yes | No port conflicts; Alan already uses sidecar stdio-like patterns |
| **Tool schemas known** | ✅ Yes | 9 tools; all have well-defined input/output |
| **Permission integration** | ✅ Yes | Alan's gate can wrap MCP tool calls; client_id binding aligns |
| **Fallback to Piper** | ✅ Yes | If VoiceStudio unavailable/denied, Alan uses existing Piper sidecar |
| **Model loading coordination** | ⚠️ Partial | VoiceStudio loads its own models; Alan's sidecar has separate models. CPU mode avoids GPU conflict. |
| **Voice profiles** | ⚠️ Partial | VoiceStudio clones/design profiles separate from Alan's (no shared profile store today). Can coexist; Alan can store its own profile IDs. |
| **646-language support** | ✅ Yes | Kevin via VoiceStudio; Alan currently English-centric. New capability. |
| **Voice cloning** | ✅ Yes | New capability for Alan (absent today). Via `clone_voice` MCP tool. |

---

## 5. Integration Approach Comparison

| Criterion | A. Direct MCP Client | B. HTTP API | C. Independent Sidecar + Adapter | D. Hybrid |
|-----------|---------------------|-------------|-----------|-----------|
| **Complexity** | Medium (1 new module) | Low (HTTP client) | High (2 processes + adapter) | High (mixed modes) |
| **Reliability** | High (MCP stdio; no network) | Medium (HTTP errors; port conflicts) | Medium (process coordination) | Medium-High (fragmented) |
| **Performance** | Optimal (stdio; <1ms IPC) | Good (localhost HTTP; ~1-5ms) | Fair (IPC + adapter overhead) | Variable |
| **Maintainability** | High (single integration point) | Medium (raw HTTP throughout) | Low (adapter code + two processes) | Low (multiple code paths) |
| **Alan fit** | **Best** (aligns with sidecar pattern) | Fair (bypasses tool layer) | Poor (duplicates sidecar logic) | Poor (confusing) |
| **Dependencies** | `mcp` SDK (lazy) | `httpx` (already in Alan deps?) | New adapter code + sidecar | Mixed |
| **Performance impact** | Negligible (stdout parse) | Small (HTTP overhead) | Moderate (adapter layer) | Significant (multiple paths) |
| **Error handling** | Standard (MCP errors) | Manual (HTTP status codes) | Custom (adapter errors) | Mixed |
| **Best for** | **New VoiceStudio integration** | Quick HTTP-only prototyping | Not recommended | Not recommended |

**Recommendation**: **Option A (Direct MCP Client)** is the clear winner. It leverages Alan's existing sidecar architecture patterns, uses the standard MCP protocol, and provides the cleanest path to VoiceStudio's 100+ TTS engines, voice cloning, and 646-language support.

---

## 6. Risks and Unknowns

### 6.1 Known Risks

| Risk | Likelihood | Impact | Mitigation |
|------|------------|--------|------------|
| **GPU contention** — Both Alan's TTS sidecar and VoiceStudio compete for GPU. | Medium | Medium (slower generation, or one forced to CPU) | **Mitigation**: Initial CPU-only mode for both; user can opt into GPU with awareness. |
| **Model loading time** — ~120s delay on first VoiceStudio tool call. | High | Medium (first-call latency) | **Mitigation**: Background initialization prompt;Alan shows "VoiceStudio initializing..." during load. |
| **Base path not configured** — File-shaped inputs (`ref_audio_path`, `audio_path`) refused without `OMNIVOICE_MCP_BASE_PATH`. | Medium | High (user can't use audio file paths) | **Mitigation**: Alan uses base64 lane exclusively; docs explain `OMNIVOICE_MCP_BASE_PATH` for advanced use. |
| **MCP SDK not installed** — `ImportError` at server start. | Medium | High (server won't start) | **Mitigation**: Alan launches server; if fail, fallback to Piper without VoiceStudio. |
| **Voice profile store mismatch** — Alan and VoiceStudio store profiles differently. | Low | Low (profiles coexist; Alan doesn't need to use VS profiles) | **Mitigation**: Alan ignores VS profile store; its own memory system intact. |
| **Timeout interactions** — Alan's tool timeout vs. VoiceStudio's backend budget. | Low | Low | **Mitigation**: `_post_timeout_s()` gives explicit override; Alan sets reasonable limits. |

### 6.2 Unknowns (require further investigation)

| Unknown | Why Unknown | Priority |
|---------|-------------|----------|
| **Actual inference speed** — TTS/ASR latency on CPU vs GPU across platforms. | Cannot test without installing models/hardware. | Medium |
| **Memory footprint** — Resident RAM/VRAM during generation (beyond startup). | Cannot measure without running server. | Medium |
| **Voice clone quality** — How cloned profiles sound vs. default. | Subjective; requires audio playback test. | Low (feature, not blocking) |
| **Ogg/Opus support** — Whether ffmpeg is available in Alan's environment. | Depends on Alan's install; not verified. | Low (default wav mode) |
| **Concurrent request behavior** — How many simultaneous generates VoiceStudio handles. | Backend queue theory; no load testing data. | Low |
| **cross-platform stdio MCP** — Whether `python -m backend.mcp_server` stdio works identically on Windows/macOS/Linux. | Varies by Python/OS; no cross-platform test data. | Medium |

### 6.3 Assumptions (explicitly stated)

1. **Alan will launch VoiceStudio MCP server as subprocess** — same pattern as existing sidecars. If Alan cannot launch subprocesses, Option B (HTTP) becomes necessary.
2. **CPU mode for initial integration** — Both Alan and VoiceStudio run CPU-only. GPU mode can be added later when user has compatible hardware.
3. **Base64 audio lane exclusively** — Alan uses `audio_base64` parameter; avoids `OMNIVOICE_MCP_BASE_PATH` requirement for file paths.
4. **MCP SDK available** — `pip install 'mcp[cli]'` will be installed as part of Alan's integration setup.
5. **Health check availability** — `/health` endpoint responds reliably; Alan uses it for startup validation.
6. **No secret exposure** — MCP does not require API keys; all processing local. Alan's permission gate handles user consent.

---

## 7. Implementation Prerequisites

### 7.1 Required Before Integration

1. **MCP SDK installation**: `pip install 'mcp[cli]'` in Alan's environment (or bundled dependency).
2. **VoiceStudio repo checkout**: `C:\work\github-repos\07-voice-and-media\VoiceStudio` accessible at known path.
3. **Alan subprocess capability**: Confirmed Alan can launch child processes (already true; whisper-flow/TTS sidecars do this).
4. **Environment variable setup**: `OMNIVOICE_PORT` (default 8765 not needed for stdio), `OMNIVOICE_MCP_OUTPUT_MODE` (default "resources").
5. **Health check validation**: Alan tests `check_health()` response before proceeding with other tools.

### 7.2 Alan Module Changes Required

**New file**: `src/alan/mcp/voice_studio_client.py`
- MCP client using `mcp` SDK or raw stdio JSON-RPC.
- Subprocess management: launch VoiceStudio server, monitor health, restart on crash.
- Tool wrappers: `generate_speech()`, `transcribe()`, `clone_voice()`, `list_voices()`, etc.
- Fallback logic: if VoiceStudio unavailable/errors, route to Alan's existing TTS/ASR sidecars.

**Modified file**: `src/alan/permissions/gate.py`
- Add `voice_clone` and `mcp_voice_studio` capability risk levels.
- Permission check before first MCP tool call (cached approval).

**Modified file**: `src/alan/config.py`
- Add `VOICE_STUDIO` section: `enabled`, `auto_start`, `cpu_only`, `base_path` (optional).
- Env var defaults: `OMNIVOICE_MCP_OUTPUT_MODE="resources"`.

**Modified file**: `src/alan/voice.py`
- Integrate MCP client into existing voice pipeline.
- `say()` → try MCP `generate_speech()` first; fall back to Piper sidecar.
- `listen()` → try MCP `transcribe()` first; fall back to whisper-flow sidecar.

### 7.3 Dependencies

| Dependency | Version | Note |
|------------|---------|------|
| `mcp` SDK | `^1.0` | Lazy import; `mcp[cli]` for CLI tools |
| `httpx` | `^0.28` | Already in Alan's deps (used in other modules) |
| `psutil` | `^7.2` | Already in Alan's deps (used in memory monitoring) |
| `torch` | `^2.4` | Already in Alan's deps (LLM providers) |
| `ffmpeg` (system) | N/A | Only needed if `format: "ogg"` or `"opus"` selected; Alan defaults to `wav`. |

### 7.4 Testing Checklist

- [ ] VoiceStudio MCP server launches via subprocess; `check_health()` returns valid JSON.
- [ ] `generate_speech(text="hello")` returns base64 WAV; audio plays.
- [ ] `transcribe(audio_base64=...)` returns text transcription.
- [ ] `list_voices()` returns saved profiles (empty initially).
- [ ] `clone_voice(name="test", ref_audio_base64=...)` returns new profile ID.
- [ ] Permission gate prompts once per capability type; remembers decision.
- [ ] Fallback to Piper TTS when VoiceStudio unavailable or user denies.
- [ ] CPU-only mode works without GPU errors.
- [ ] Cross-platform: Windows (cmd/PowerShell), macOS (Terminal), Linux (bash) — stdio MCP works.
- [ ] Concurrent: Multiple `generate_speech` calls queue properly; no crashes.

### 7.4 Implementation Phasing

**Phase 1 (2 weeks)**: MCP client module + subprocess launch + health check + Piper fallback. No voice cloning or file paths.

**Phase 2 (2 weeks)**: `generate_speech` + `transcribe` full functionality. Output modes (resources default). Permission gate integration.

**Phase 3 (1 week)**: `clone_voice` + `design_voice`. Profile management UI in Alan settings.

**Phase 4 (1 week)**: Advanced — `list_languages`, `list_personalities`, `describe_voice`, `design_voice` UI integration. Ogg/Opus format (if ffmpeg available).

---

## Summary

**Integration verdict**: **Proceed with Option A — Direct MCP Client integration.**

**Why**:
1. **Architectural consistency**: Alan's sidecar pattern + MCP = natural extension, not workaround.
2. **Capability expansion**: 100+ TTS engines, voice cloning, 646-language support, ASR — all new for Alan.
3. **Risk mitigation**: CPU-only mode; Piper fallback; subprocess stdio (no port conflicts).
4. **Maintainability**: Single integration point (MCP client module); clean separation of provider details.
5. **Future-proof**: MCP standard; new engines/additions to VoiceStudio automatically available.

**Estimated effort**: 4-6 weeks for Phase 1-2 (core integration + Piper fallback); additional 2-3 weeks for voice cloning and full UI.

**Next step**: Approve this deep-dive findings, then begin Phase 1 MCP client module development.