# ALAN — PHASE 2B-7: AUDIO OWNERSHIP ARCHITECTURE DECISION

**Project:** C:\work\Alan  
**Date:** 2026-11-21  
**Phase:** 2B-7 (Audio Ownership Architecture Decision)  
**Status:** Analysis complete — decision recorded  
**Constraint respected:** No source code modified, no dependencies installed, ADR-003 untouched.

---

## 1. Current Architecture

### Processes and port map

| Process | Environment | Port | Role |
|---------|-------------|------|------|
| Main Alan process | `env\python` (main .venv) | 8767 (Neon HTTP) | Orchestrator, chat, CLI, tool registry, model router |
| Whisper STT sidecar | `env\whisper\python` | 8181 (`/ws`, `/ready`) | Whisper inference on `tiny.en.pt` / `small.pt` |
| TTS sidecar (Piper) | `env\tts\python` | 8182 (`/synthesize`, `/ready`) | Piper TTS synthesis, WAV output |
| (OmniVoice sidecar) | `env\tts\python` | (8182, alternate) | GPU-class TTS, not default |

### Who opens physical audio devices today

| Device | Opens it | Environment | Mechanism |
|--------|----------|-------------|-----------|
| Microphone (input) | `src\whisper_recorder.py` | `env\whisper\python` (sidecar) | PyAudio `stream.read()` blocking loop, 16 kHz mono int16, 1024-sample frames |
| Speaker (output) | `winsound.PlaySound()` | Main process (via `voice.py:_play()`) | Windows default output device only, synchronous/blocking, no timing callback |

### Current logical coordination

| Component | Location | Purpose |
|-----------|----------|---------|
| `AudioCoordinator` | `src\alan\audio_coordinator.py` | Token-based mic/TTS mutual exclusion within one process |
| `AudioEngine` | `src\alan\audio_engine.py` | Logical session ownership + bounded PCM reference buffer + drift diagnostics (no PyAudio in main env — imports cleanly because `pyaudio` is lazy) |
| `SpeechOutput` | `src\alan\speech_output.py` | TTS queue, priority, interrupt, health checks; delegates to `voice.say()` |
| `voice.listen()` | `src\alan\voice.py` | Spawns `whisper_recorder.py` as subprocess; captures stdout transcript |

### Critical gap in current state

The `AudioEngine` in the main process owns **no physical devices**. PyAudio is not installed in `C:\work\Alan\.venv` (verified during Phase 2B-6). The microphone is opened exclusively by `whisper_recorder.py` running in the whisper sidecar interpreter. Speaker playback goes through `winsound.PlaySound()` in the main process, which:
- Is synchronous and blocking (no callback, no timing)
- Plays only through the Windows default output device
- Provides no playback start/end timestamp
- Cannot be interrupted mid-utterance

This means **no process currently enforces exactly-one-owner across Neon vs CLI**, and the main process cannot open either physical device itself.

---

## 2. ADR-003 Requirements

From `docs/decisions/architecture-decisions.md` (ADR-003) and `docs/integrations/dependencies.md`:

| Requirement | Text | Relevance to audio |
|-------------|------|-------------------|
| **Isolated sidecar** | "Run browser-use in its own sidecar environment… reached only through Alan's BrowserProvider over a loopback HTTP boundary." | Heavy, exactly-pinned stacks stay out of the main env. |
| **Conflict avoidance** | "browser-use pins openai==2.26 (Alan has 3.24.0), rich==14.3 (Alan has 15.0), requests==2.33 (Alan has 2.34.2), posthog==7.7 (Alan has 7.62.1). Installing it in place would downgrade Alan's OpenAI provider." | PyAudio pulls PortAudio/numpy websocket-client; installing in main env risks touching the verified provider layer. |
| **Minimal main env** | "Heavy or conflicting stacks are NOT installed here; they live in isolated sidecar environments." | Main env must stay free of PyAudio/torch/websocket-client unless explicitly justified. |
| **Sidecar cannot import alan** | "Neither sidecar environment has ..\..\src on its ._pth, so the sidecar physically cannot import alan." | An audio sidecar must be a standalone process boundary, not an importable Alan module. |
| **Zero host installs** | "Everything needed sits inside the Alan directory." | No host Python, no registry writes, no `pip` outside the project folder. |
| **Keyless by default** | "No integration may require a cloud key to function." | All audio processing stays local (no cloud STT/TTS). |

ADR-003's spirit: **keep the main environment minimal and stable; push heavy or version-conflicting stacks into sidecars reached over loopback HTTP/WebSocket.**

---

## 3. Option A: Main-process physical ownership

### Description

PyAudio (and PortAudio, bundled in the PyAudio wheel on Windows) is installed into `C:\work\Alan\.venv`. The `AudioEngine` directly opens the microphone input stream and speaker output stream via PyAudio callback streams. Whisper remains inference-only on 8181; the main process streams captured PCM frames to the whisper `/ws` endpoint. TTS playback goes through the engine's output stream instead of `winsound.PlaySound()`.

### Analysis

| Criterion | Assessment |
|-----------|------------|
| **Dependency isolation** | **Violates ADR-003.** PyAudio is not in the main env for a deliberate reason. Installing it adds `pyaudio==0.2.14` (with bundled PortAudio DLL) to a verified environment. Phase 2B-6 confirmed this requires explicit authorization. |
| **Audio latency** | Best possible — same-process, no IPC between capture and playback. ~31 ms mic→TTS offset measured in Phase 2B-3 prototype. |
| **Duplex synchronization** | Best possible — same clock domain (`time.monotonic()`), same process, no serialization. Drift measurable via engine timing. |
| **IPC overhead** | None for audio; only WebSocket frames to whisper sidecar for inference. |
| **Device lifecycle** | Engine owns open/close; `atexit` + `shutdown()` for cleanup; cross-process mutex via kernel named mutex. |
| **Crash recovery** | Mutex is kernel-owned → auto-released on process death. Engine `shutdown()` closes streams. |
| **Cross-process ownership** | Solved by named mutex in main process (Neon and CLI both use it). |
| **Mutex requirements** | One named mutex, 5s timeout, auto-release on process termination. |
| **Buffer management** | Bounded input/output ring buffers in engine; drop counting. |
| **Drift measurement** | Same-process timestamps; accurate to ~1 ms. |
| **Windows compatibility** | Proven via whisper sidecar (PyAudio 0.2.14 enumerates 34 devices on this Windows 11 machine). |
| **Maintainability** | Audio logic centralized in one process; no new IPC protocol to maintain. |
| **Testing complexity** | Mocked unit tests possible; physical hardware tests need PyAudio in main env (not authorized). |

### Key defect

**Breaks ADR-003's core invariant** — the main environment deliberately excludes heavy/pinned stacks. PyAudio 0.2.14 on Windows bundles PortAudio and pulls numpy/websocket-client transitively. The project's `requirements.txt` explicitly scopes the main env to "the provider layer, CLI, desktop app, tool registry and memory providers" and lists sidecars precisely because "heavy or conflicting stacks are NOT installed here."

Verdict: **Architecturally non-compliant unless ADR-003 is amended** (which this phase is forbidden from doing).

---

## 4. Option B: Dedicated Audio I/O sidecar

### Description

A new **Alan Audio sidecar** runs in its own embeddable Python environment (`env\audio\python`) with PyAudio installed. It owns the physical microphone and speaker via callback streams. The main process `AudioEngine` becomes a **logical session manager** that talks to the audio sidecar over loopback (WebSocket or HTTP). Whisper remains inference-only on 8181; Piper remains synthesis-only on 8182. The audio sidecar bridges between them:

- **Capture path:** Main process requests mic open → audio sidecar opens PyAudio input stream → PCM frames flow over WebSocket to main process → main process forwards to whisper `/ws` (8181).
- **Playback path:** Main process synthesizes via Piper (8182) → WAV PCM flows over WebSocket to audio sidecar → audio sidecar plays via PyAudio output stream.
- **Duplex:** Both streams active simultaneously in the audio sidecar; same clock domain there.
- **Cross-process ownership:** Audio sidecar is a single process → exactly one physical device owner by construction; no cross-process mutex needed between Neon and CLI because both talk to the same audio service.

### Process ownership diagram

```
┌─────────────────┐     loopback (WS/HTTP)      ┌──────────────────────┐
│   Neon desktop  │◄─────────────────────────────│   Audio sidecar      │
│   (main env)    │                             │   (env\audio\python) │
│  AudioEngine    │                             │  PyAudio input+output  │
│  (logical only) │────────────────────────────►│  owns mic + speaker    │
│                 │                             └──────────┬───────────┘
└─────────────────┘                                       │
        ▲                                                 │
        │ loopback WS                                     ▼
┌─────────────────┐                         ┌──────────────────────┐
│     CLI         │◄─────────────────────────│   whisper sidecar    │
│   (main env)    │    WebSocket /ws (8181)  │   (env\whisper\python) │
│                 │     WAV/PCM frames       │  inference only        │
└─────────────────┘                         └──────────┬───────────┘
        ▲                                               │
        │ HTTP POST /synthesize (8182)                  │ PCM playback
        │                                               ▼
┌─────────────────┐                         ┌──────────────────────┐
│   SpeechOutput  │─────────────────────────│   TTS sidecar        │
│   (main env)    │     WAV bytes           │   (env\tts\python)   │
└─────────────────┘                         │   synthesis only       │
                                            └──────────────────────┘
```

### Audio data-flow diagram

**Capture (mic → whisper):**
```
Physical mic
   │ PyAudio callback (16 kHz mono int16)
   ▼
Audio sidecar input stream
   │ WebSocket binary frames (1024 samples = 64 ms)
   ▼
Main process AudioEngine (logical session + bounded buffer)
   │ WebSocket binary frames forwarded
   ▼
Whisper sidecar /ws (8181) → inference → transcript text
   │ JSON final results
   ▼
Main process → orchestrator pipeline
```

**Playback (Piper → speaker):**
```
Orchestrator reply text
   │ POST /synthesize
   ▼
TTS sidecar /synthesize (8182) → WAV bytes
   │ WebSocket binary frames (PCM)
   ▼
Main process AudioEngine (plays reference + routes)
   │ WebSocket binary frames forwarded
   ▼
Audio sidecar output stream → Physical speaker
```

### Analysis

| Criterion | Assessment |
|-----------|------------|
| **Dependency isolation** | **Fully compliant.** PyAudio stays in its own sidecar env. Main env untouched (ADR-003 preserved). |
| **Audio latency** | One IPC hop (WebSocket) between main process and audio sidecar for both capture and playback. Additional ~5–15 ms serialization overhead vs Option A. Acceptable for push-to-talk; not yet measured for duplex. |
| **Duplex synchronization** | Both streams in the *same* audio sidecar process → same clock domain there. Main process sees framed timestamps, not sample-accurate DAC/ADC times. Drift measurable at sidecar level. |
| **IPC overhead** | WebSocket framing per 64 ms frame (~2 KB PCM + overhead). Continuous push-to-talk turns generate ~16 frames/sec per direction. Negligible CPU on this hardware. |
| **Device lifecycle** | Audio sidecar owns open/close; main process requests via control frames. Sidecar shutdown → devices released. |
| **Crash recovery** | Audio sidecar crash = temporary loss of mic/speaker; main process degrades gracefully (logs, falls back to text-only). Restart the sidecar to recover. |
| **Cross-process ownership** | Solved by construction — one audio sidecar process is the single device owner. Neon and CLI both connect to it; the service serializes device access internally. |
| **Mutex requirements** | No cross-process mutex needed between Neon and CLI (single audio service). Internal threading lock in sidecar serializes mic vs TTS within duplex mode. |
| **Buffer management** | Bounded input/output buffers in audio sidecar; drop counting exposed via status endpoint. |
| **Drift measurement** | Sidecar records input/output callback timestamps; exposes `/timing` or equivalent. Main process sees frame-level timestamps. |
| **Windows compatibility** | Proven: PyAudio 0.2.14 works in whisper sidecar env on this Windows 11 machine. Same pattern applies to audio sidecar. |
| **Maintainability** | New IPC protocol to maintain (WebSocket control frames). Two processes to deploy instead of one. More surface area but cleaner isolation. |
| **Testing complexity** | Mocked unit tests for main-process logic; integration tests against a stub audio sidecar; physical hardware tests need audio sidecar env (already has PyAudio). |

### Key advantage

**Exactly-one-owner by construction.** The audio sidecar is a single process that owns both physical devices. Neon and CLI are clients. No possibility of two processes independently opening the mic or speaker. No cross-process mutex needed between Alan interfaces.

### Key disadvantage

New IPC protocol and an additional long-running process. Latency added by WebSocket framing (acceptable for push-to-talk, unverified for low-latency duplex).

---

## 5. Comparison Summary

| Criterion | Option A (main process) | Option B (audio sidecar) |
|-----------|------------------------|--------------------------|
| ADR-003 compliance | ❌ Violates (PyAudio in main env) | ✅ Fully compliant |
| Exactly one mic owner | ⚠️ Via mutex (fragile across processes) | ✅ By construction (single process) |
| Exactly one speaker owner | ⚠️ Via mutex | ✅ By construction |
| No silent fallback claiming ownership | ✅ Explicit fallback | ✅ Explicit fallback |
| Same clock domain mic+playback | ✅ Same process | ✅ Same sidecar process |
| IPC overhead | None | WebSocket framing (~5–15 ms) |
| Crash recovery | Mutex auto-release | Sidecar restart |
| Maintainability | Simpler (one process) | More moving parts (sidecar + IPC) |
| Testing complexity | Blocked (no PyAudio in main env) | Feasible (sidecar already has PyAudio) |
| Windows compatibility | Proven (sidecar) | Proven (sidecar) |

---

## 6. Recommended Architecture: Option B

**Adopt the dedicated Audio I/O sidecar.** It is the only option that satisfies every critical requirement:

1. **Exactly one physical microphone owner** — the audio sidecar process.
2. **Exactly one physical speaker owner** — the audio sidecar process.
3. **No independent device access** — Neon and CLI connect to the audio service; whisper_recorder.py no longer opens the mic directly.
4. **No silent fallback claiming unified ownership** — fallback to subprocess whisper_recorder.py is explicit and labeled.
5. **Explicit startup/shutdown** — audio sidecar started/stopped like whisper and TTS sidecars (PowerShell lifecycle scripts).
6. **Reliable recovery** — sidecar crash degrades gracefully; restart recovers.
7. **Preserve Whisper WebSocket protocol** — main process still sends start/audio/flush/stop frames to whisper on 8181.
8. **Preserve TTS behavior** — `say()` never falls back silently; Piper synthesis unchanged.
9. **ADR-003 preserved** — PyAudio stays out of the main environment.

### Which component owns what

| Concern | Owner | Location |
|---------|-------|----------|
| Physical microphone | Audio sidecar | `env\audio\python`, PyAudio input stream |
| Physical speaker | Audio sidecar | `env\audio\python`, PyAudio output stream |
| Logical mic/TTS sessions | Main process `AudioEngine` | `src\alan\audio_engine.py` |
| Whisper inference | Whisper sidecar | `env\whisper\python`, port 8181 |
| TTS synthesis | TTS sidecar | `env\tts\python`, port 8182 |
| Cross-interface device arbitration | Audio sidecar internal lock | `env\audio\python` |
| Audio IPC protocol | Main process ↔ audio sidecar | Loopback WebSocket (new port, e.g. 8183) |

### How audio frames move between processes

1. **Mic capture:** Audio sidecar PyAudio callback → WebSocket binary frames → main process `AudioEngine` input buffer → main process forwards PCM to whisper `/ws` (8181).
2. **TTS playback:** Piper WAV bytes → main process `AudioEngine` output buffer → WebSocket binary frames → audio sidecar PyAudio output callback → speaker.
3. **Control:** Main process sends `open_mic`, `close_mic`, `open_output`, `close_output`, `submit_pcm` control frames; audio sidecar acknowledges.

---

## 7. Required Code Changes

### New files

| File | Purpose |
|------|---------|
| `src\audio_sidecar.py` | Standalone audio sidecar script (PyAudio input/output streams, WebSocket server for main process control + PCM transport) |
| `scripts\audio-serve.ps1` | Start/stop/status lifecycle script for the audio sidecar |
| `scripts\setup-audio.ps1` | Build `env\audio\python` with PyAudio |
| `docs\integrations\audio.md` | Documentation for the audio sidecar integration |

### Modified files

| File | Change |
|------|--------|
| `src\alan\audio_engine.py` | Becomes logical session manager only; adds WebSocket client to audio sidecar; removes direct PyAudio stream ownership (kept as optional fallback) |
| `src\alan\voice.py` | `listen_via_engine()` streams PCM from audio sidecar to whisper `/ws`; `_play_via_engine()` routes WAV PCM to audio sidecar instead of winsound |
| `src\alan\desktop\neon_server.py` | `/api/voice/listen` talks to audio sidecar for device reservation; cross-process mutex no longer needed between Neon and CLI |
| `src\alan\cli.py` | `voice` and `chat` voice mode use audio sidecar for mic capture |
| `src\alan\desktop\window_neon.py` | Starts/stops audio sidecar lifecycle; wires `audio_engine` to it |
| `src\alan\speech_output.py` | No change (delegates to `voice.say()`) |
| `src\whisper_recorder.py` | **Deprecated** — mic capture moves to main process via audio sidecar; keep for fallback compatibility but do not use in production path |

### What must NOT change

- Whisper WebSocket protocol (start/audio/flush/stop) — preserved
- TTS synthesis via Piper on 8182 — preserved
- `say()` contract (never raises, returns `(bool, str)`) — preserved
- `AudioCoordinator` token semantics — preserved as logical layer
- Orchestrator, model router, memory, permission gate — untouched

---

## 8. Migration Strategy

### Phase 1: Build the audio sidecar (no main-process changes)
1. Create `scripts\setup-audio.ps1` — builds `env\audio\python` with `PyAudio==0.2.14`.
2. Create `src\audio_sidecar.py` — PyAudio input/output streams + WebSocket server for control + PCM transport.
3. Create `scripts\audio-serve.ps1` — start/stop/status lifecycle.
4. Verify sidecar can open mic and speaker streams simultaneously (duplex) in isolation.

### Phase 2: Wire main process to audio sidecar
1. Extend `AudioEngine` with a WebSocket client to the audio sidecar; logical session layer only.
2. Update `voice.py:_play_via_engine()` to route WAV PCM to audio sidecar output stream.
3. Update `voice.py:listen_via_engine()` to request mic from audio sidecar and forward PCM to whisper `/ws`.
4. Keep `winsound.PlaySound()` as explicit fallback when audio sidecar is unreachable.

### Phase 3: Integrate Neon and CLI
1. `window_neon.py` starts audio sidecar on desktop launch; wires `audio_engine` to it.
2. `cli.py` voice command and chat voice mode use audio sidecar.
3. `neon_server.py` `/api/voice/listen` reserves mic through audio sidecar; removes cross-process mutex (no longer needed between interfaces).

### Phase 4: Deprecate old paths
1. Mark `whisper_recorder.py` direct mic access as fallback-only.
2. Remove direct PyAudio stream ownership from main process `AudioEngine` (keep as optional, clearly labeled fallback).
3. Update `alan doctor` to report audio sidecar status.

### Rollback
If the audio sidecar proves unstable, revert to Phase 2B-5 state (main-process `AudioEngine` with explicit `winsound` fallback; `whisper_recorder.py` subprocess for mic). No data loss; all changes are additive.

---

## 9. Testing Strategy

### Unit tests (mocked, main process)
| Test | Purpose |
|------|---------|
| `AudioEngine` reserves/releases mic and TTS logically | Logical session layer |
| `AudioEngine` falls back gracefully when audio sidecar unreachable | Degradation |
| `voice.listen_via_engine()` returns empty transcript on sidecar failure | Never raises |
| `voice._play_via_engine()` routes WAV to sidecar or falls back | Playback path |
| Cross-interface: Neon and CLI cannot both hold mic | Serialization via audio sidecar |

### Integration tests (stub audio sidecar)
| Test | Purpose |
|------|---------|
| Main process ↔ audio sidecar WebSocket control frames | open/close mic, open/close output |
| PCM frames flow mic → audio sidecar → whisper `/ws` | Capture transport |
| WAV PCM flows TTS sidecar → main process → audio sidecar → speaker | Playback transport |
| Duplex: mic + output active simultaneously | Same sidecar clock domain |
| Buffer overflow drop counting | Bounded buffer behavior |

### Physical hardware tests (audio sidecar env, already has PyAudio)
| Test | Purpose |
|------|---------|
| Mic capture: 16 kHz mono int16, frame sequence, timestamps | Verify capture format |
| Speaker playback: Piper WAV through PyAudio output | Verify playback |
| Simultaneous capture + playback: frame drops, drift | Verify duplex |
| Sidecar crash recovery: restart and re-acquire devices | Verify resilience |
| Neon vs CLI: second interface denied while first owns devices | Verify single owner |

### Regression tests
| Suite | Purpose |
|-------|---------|
| All 171 existing audio tests | No regression |
| Full project test suite (1,628 passed / 34 pre-existing failures) | No new failures |

---

## 10. Risks and Unresolved Questions

| Risk | Mitigation |
|------|------------|
| **IPC latency adds noticeable delay to push-to-talk** | Measure end-to-end mic→transcript latency; if too high, increase frame size or use larger PCM chunks. |
| **Audio sidecar crash leaves devices locked** | Kernel handles are released when the process dies; no stale state. Restart sidecar to recover. |
| **Two sidecars (whisper + audio) both need PyAudio** | Each has its own env; disk cost is acceptable (~50 MB each). |
| **WebSocket framing overhead for continuous duplex** | Push-to-talk only (per requirements); continuous listening is explicitly deferred. |
| **Main process must handle sidecar startup delay** | `audio-serve.ps1 -Status` readiness probe; main process retries with clear error messages. |
| **No cross-process mutex between Neon and CLI needed, but audio sidecar must serialize internally** | Internal threading lock in sidecar; duplex mode allowed only via explicit session. |
| **Drift measurement across process boundary** | Sidecar records input/output callback timestamps; exposes via status endpoint. Main process sees frame-level monotonic timestamps. |
| **Windows WASAPI vs MME device selection** | Audio sidecar enumerates devices at startup; configurable input/output device index in settings. |

### Unresolved questions (deferred to Phase 2B-8+)

1. **Exact IPC port for audio sidecar** — candidate: 8183 (next free after 8181 whisper, 8182 TTS).
2. **WebSocket vs HTTP for control frames** — WebSocket chosen for streaming PCM; confirm no proxy/firewall issues on loopback.
3. **Audio sidecar env size** — PyAudio + websocket-client adds ~50 MB; acceptable on 4 GB machine?
4. **Does the audio sidecar need to be startable independently of Neon/CLI?** — Yes, like whisper and TTS sidecars, for `alan doctor` reporting and manual lifecycle.
5. **Should `whisper_recorder.py` be deleted?** — No; keep as deprecated fallback. Delete only after Phase 2B-8 confirms the audio sidecar path is production-proven.

---

## Decision Summary

**Recommended: Option B — Dedicated Audio I/O sidecar.**

This is the only architecture that satisfies all critical requirements while respecting ADR-003's dependency isolation. The audio sidecar becomes the single owner of both physical devices; Neon and CLI are clients; the main process `AudioEngine` is a logical session manager. No source code is modified in this phase; implementation proceeds in Phase 2B-8.

**Next phase (2B-8):** Implement the audio sidecar (`src\audio_sidecar.py`, `scripts\audio-serve.ps1`, `scripts\setup-audio.ps1`) and wire the main process to it.
