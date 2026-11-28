# ALAN VOICE MODE — PHASE 0 FINAL REPORT

**Status:** Complete — READ-ONLY architecture audit  
**Date:** 2026-11-20  
**Classification:** ARCHITECTURAL  
**Restriction:** No source code was modified. No dependencies installed.

---

## 1. Executive Summary

Alan already has the core audio infrastructure for Voice Mode: whisper-flow STT (port 8181), three TTS engines (port 8182), PyAudio microphone capture, `SpeechOutput` queue/interrupt, and a `ThreadingHTTPServer` on port 8767 serving the neon UI. Voice input is wired end-to-end at the code level (`voice.py`, `whisper_recorder.py`, `/api/voice/listen`) but is **not yet integrated into a natural conversational flow**.

The single most important finding is an **unmitigated echo risk**: with a big speaker, TTS playback bleeds into the microphone, and nothing prevents the mic from opening while Alan is speaking. This creates a feedback loop (speaker → mic → transcript → reply → TTS → speaker). This must be resolved before Voice Mode is usable.

**Recommended approach:** Do NOT build a new real-time speech-to-speech provider. Instead, use the existing whisper + TTS pipeline as the primary path (it is installed, tested, and integrated), and add a **mic-during-TTS guard** (`SpeechOutput.is_playing()` check + tail decay + interrupt-on-press) to prevent echo. The locked architecture's "primary real-time provider + whisper fallback" can be inverted pragmatically: whisper is the working path now; a future RT provider can slot into the same `voice.listen()`/`say()` seams.

---

## 2. Verified Existing Architecture

| Layer | Component | File | Status |
|---|---|---|---|
| Entry | `run_desktop_neon.py` → `AlanNeonWindow` (PySide6 + QWebEngineView) | `run_desktop_neon.py` | Existing |
| HTTP server | `ThreadingHTTPServer` on 127.0.0.1:8767 | `neon_server.py:36, 878` | Existing |
| Composition root | `build_runtime()` — bus → gate → memory → tools → router → orchestrator | `runtime.py:514` | Existing |
| Intelligence | `Orchestrator.run()` — recall → plan → route → execute → memory → answer | `orchestrator.py:303` | Existing |
| Model routing | `ModelRouter` with circuit breaker, failover, privacy filter | `models/router.py:93` | Existing |
| STT | whisper-flow sidecar (FastAPI) on 8181; `voice.listen()` / `whisper_recorder.py` | `vendor\whisper-flow\` | Existing |
| TTS | Piper (RTF 0.2), OmniVoice (RTF 356, unusable), Qwen3-TTS (opt-in) | `tts_server_*.py` | Existing |
| TTS queue | `SpeechOutput` — priority, interrupt, health check | `speech_output.py:35` | Existing |
| Mic capture | PyAudio, 16 kHz mono int16, silence detection, device pinning | `whisper_recorder.py` | Existing |
| Turn ownership | `threading.Condition` with owner tracking — serializes all turns | `assistant.py:134` | Existing |
| Permission gate | `PermissionGate` — ceiling, policies, rules, guards | `permissions/gate.py:51` | Existing |
| Memory | SQLite default + cognee/mem0/json providers; `MemoryObserver` | `memory/providers/` | Existing |
| UI state | Vanilla JS; polling for voice/camera status | `index.html` | Existing |

**Device measurement (this session):** USB PnP Sound Device at PyAudio index 8 (44100 Hz mono) showed strong signal (peak 32761). Index 1 (same name, different host API) was silent. **Index 8 is the verified working mic.** `settings.toml` already has `device = 8`.

---

## 3. Existing Reusable Components

All of these can be reused for Voice Mode with zero or minimal changes:

- **`voice.listen(settings)`** — records one utterance, returns transcript. Blocks until silence or `max_seconds`. Raises `RuntimeError` on failure.
- **`voice.say(text)`** — synthesizes + speaks; never raises; failures cost only sound.
- **`SpeechOutput.is_playing()` / `.stop()` / `.speak()`** — queue, interrupt, health check.
- **`voice.ready(settings)` / `voice.mode_status(settings)`** — sidecar readiness check.
- **`Orchestrator.run(transcript)`** — voice text enters the same pipeline as typed text.
- **`ModelRouter.complete()` / `.stream()`** — reply generation with failover.
- **`PermissionGate`** — voice transcript is plain text, no new capabilities or risk.
- **`Alan._turn_cond`** — prevents concurrent voice/text execution.
- **`/api/voice/status` + `/api/voice/listen`** — neon HTTP endpoints for voice (already implemented).
- **Mic button UI** — already in `index.html` with listening state and auto-send.

---

## 4. Missing Capabilities

| Capability | Severity | Status | Detail |
|---|---|---|---|
| Mic-during-TTS guard | CRITICAL | Missing | No `is_playing()` check before opening mic; no echo cancellation; no tail decay |
| Interruptible TTS playback | HIGH | Missing | `winsound.PlaySound` is synchronous; cannot barge-in mid-utterance |
| `scripts\whisper-serve.ps1` | HIGH | Missing | Sidecar launcher script referenced in `voice.py:656` but file does not exist |
| Continuous / wake-word listening | MEDIUM | Missing | Push-to-talk only; no VAD-based always-on mode |
| ML-based VAD / noise suppression | MEDIUM | Missing | Amplitude threshold only (`peak()`); no webrtcvad/silero/AEC |
| Output device selection | LOW | Missing | TTS always uses default speaker; cannot isolate from mic |
| Streaming TTS (token-by-token audio) | LOW | Missing | All synthesis is synchronous WAV |
| Transcript pre-send review | LOW | Missing | Auto-sends on listen complete; no edit/cancel |
| Voice settings UI panel | LOW | Missing | Device/threshold/model only in `settings.toml` |

---

## 5. Integration Points

| Integration Point | File:Line | How Voice Uses It |
|---|---|---|
| `voice.listen(settings)` | `voice.py:194` | STT capture; called by `/api/voice/listen` |
| `voice.say(text)` | `voice.py:482` | TTS talk-back; already called in `/api/chat` line 484 |
| `SpeechOutput.is_playing()` | `speech_output.py:94` | Echo guard — check before enabling mic |
| `SpeechOutput.stop()` | `speech_output.py:83` | Interrupt lingering speech on mic press |
| `AlanNeonWindow.start_voice_sidecar()` | `window_neon.py:308` | Lazy whisper sidecar start on first mic use |
| `AlanNeonWindow._stop_voice_sidecar()` | `window_neon.py:374` | Cleanup on window close |
| `_alan_lock` | `neon_server.py:59` | Serializes HTTP access to Alan runtime |
| `Orchestrator.run()` | `orchestrator.py:303` | Voice transcript → full intelligence pipeline |
| `ModelRouter.complete()` | `models/router.py:294` | Reply generation with failover |
| Mic button (`index.html`) | `index.html:760-837` | UI trigger for listen → transcript → send |

---

## 6. Architecture Diagram (Proposed)

```
┌─────────────────────────────────────────────────────────────────┐
│                    Neon UI (port 8767)                          │
│  ┌─────────────┐  ┌─────────────────────────────────────────┐  │
│  │  Mic Button │──►│  POST /api/voice/listen                  │  │
│  │  (click)    │   │   → voice.listen() (whisper, idx 8)      │  │
│  └─────────────┘   │   → transcript → textarea → send()       │  │
│                    │  GET /api/voice/status                   │  │
│                    │   → sidecar ready + is_playing()         │  │
│  ┌─────────────┐   └─────────────────────────────────────────┘  │
│  │   TTS plays │◄────────────────────────────────────────────┘  │
│  │  (winsound) │           speech_output.speak(reply)           │
│  └─────────────┘                                                │
└─────────────────────────────────────────────────────────────────┘
                              │
                              ▼ (transcript is plain text)
┌─────────────────────────────────────────────────────────────────┐
│                    Alan Intelligence                            │
│  Orchestrator.run() → recall → plan → route → execute → answer  │
│  ModelRouter.complete() (failover, circuit breaker)             │
│  PermissionGate (no new risk — plain text)                      │
└─────────────────────────────────────────────────────────────────┘
                              │
              ┌───────────────┴───────────────┐
              ▼                               ▼
    ┌──────────────────┐           ┌──────────────────┐
    │ whisper sidecar  │           │   TTS sidecar    │
    │   (port 8181)    │           │   (port 8182)    │
    │  PyAudio mic idx │           │  winsound →      │
    │        8         │           │  default speaker │
    └──────────────────┘           └──────────────────┘
```

**Echo guard flow (proposed):**
1. User clicks mic → frontend calls `POST /api/voice/listen`
2. Backend checks `speech_output.is_playing()` → if true, returns error ("Alan is speaking")
3. Backend calls `speech_output.stop()` (interrupts any lingering reply)
4. Backend waits 500 ms (tail decay)
5. Backend calls `voice.listen(settings)` → opens mic index 8, streams to whisper
6. Transcript returned → frontend puts in textarea → calls `send()` → `/api/chat`
7. Reply generated → `speech_output.speak(reply)` → TTS plays → mic button disabled during playback

---

## 7. Component Responsibilities (Proposed)

| Component | Responsibility | New or Existing |
|---|---|---|
| `neon_server.py` `/api/voice/listen` | Echo guard: check `is_playing()`, `stop()`, tail decay, call `voice.listen()` | Existing (needs guard added) |
| `neon_server.py` `/api/voice/status` | Sidecar readiness + speaking state for UI button enable/disable | Existing |
| `window_neon.py` `start_voice_sidecar()` | Lazy whisper sidecar launch under Windows Job Object | Existing |
| `window_neon.py` `_stop_voice_sidecar()` | Cleanup on close | Existing |
| `index.html` mic button | Click → listen → transcript → send; disabled while `is_playing()` | Existing (needs guard wiring) |
| `voice.py` `listen()` / `say()` | STT capture / TTS synthesis + playback | Existing |
| `speech_output.py` `SpeechOutput` | Queue, interrupt, `is_playing()` | Existing |
| `whisper_recorder.py` | PyAudio capture, WebSocket stream, silence detection | Existing |
| `orchestrator.py` `run()` | Intelligence pipeline for voice transcript | Existing |
| `models/router.py` | Reply generation with failover | Existing |

---

## 8. Dependency Requirements

| Dependency | Source | Status |
|---|---|---|
| whisper-flow sidecar | `vendor\whisper-flow\` (git-ignored) | Installed |
| tiny.en.pt / small.pt models | `vendor\whisper-flow\whisperflow\models\` | Installed (75 MB + 460 MB) |
| PyAudio + websocket-client | `env\whisper\python\` | Installed |
| Piper TTS | `env\tts\python\` | Installed |
| `scripts\whisper-serve.ps1` | **MISSING** — must be created | Not present |
| `scripts\tts-serve.ps1` | `scripts\` | Present |
| Windows Job Object API | `ctypes.windll.kernel32` | Available (already used) |

No new pip packages or external dependencies are required for the basic Voice Mode (whisper + TTS). The locked architecture's "real-time speech-to-speech provider" would require new dependencies (e.g., a streaming TTS/STT service) and is recommended as a future phase, not Phase 1.

---

## 9. Performance Risks

| Risk | Severity | Detail | Mitigation |
|---|---|---|---|
| Blocking `listen()` holds HTTP worker | MEDIUM | `ThreadingHTTPServer` worker blocked up to 60s+; other Alan ops queue behind `_alan_lock` | Keep `max_seconds=60`; consider running listen in a separate thread |
| Whisper model load latency | MEDIUM | First listen pays model load (~1-2s tiny.en; longer for small) | Sidecar loads model eagerly at start |
| Synchronous TTS playback | HIGH | `winsound.PlaySound` blocks until WAV finishes; user cannot barge-in | Accept for Phase 1; add interrupt button in Phase 2 |
| Echo with big speaker | CRITICAL | Speaker → mic → feedback loop | Mic-during-TTS guard + tail decay + interrupt-on-press |
| No output device isolation | LOW | TTS always on default speaker | Accept for Phase 1; add device selection later |

---

## 10. Security Considerations

| Consideration | Detail | File:Line | Risk |
|---|---|---|---|
| Voice transcript is plain text | No new capabilities elevated by voice input | `voice.py:10-14` | Low |
| Permission gate applies normally | Voice-triggered tool use goes through same gate | `orchestrator.py:1008-1082` | Low |
| Secrets in transcript | `redact()` masks credentials in logs/memory | `interfaces/types.py:355` | Low |
| Mic access | OS-level Windows permission; Alan does not manage | `whisper_recorder.py:190-211` | Low |
| Sidecar localhost only | Whisper/TTS bind to 127.0.0.1; no external exposure | `tts_server_piper.py:88`, `voice.py:55` | Low |
| No credentials in voice path | API keys never pass through audio pipeline | Verified | Low |

---

## 11. Concurrency Risks

| Risk | Severity | Detail | Mitigation |
|---|---|---|---|
| Mic-open-during-TTS echo | CRITICAL | No guard; feedback loop with speaker | `is_playing()` check + `stop()` + tail decay |
| Blocking listen under `_alan_lock` | HIGH | Serializes all Alan operations during capture | Current code releases lock around `listen()` |
| Two concurrent voice turns | LOW | `_turn_cond` serializes; second blocks | Existing turn ownership |
| TTS queue + interrupt race | LOW | `stop()` sets event, joins thread; dispatch checks event | Existing `SpeechOutput` design |
| Camera + mic simultaneous | LOW | Different devices; no contention expected | N/A |

---

## 12. Hybrid Fallback Strategy

The locked architecture specifies:
- **Primary:** Real-time speech-to-speech provider
- **Fallback:** Existing Whisper ASR + Piper TTS

**Recommended inversion for Phase 1:** Use Whisper + Piper as the **working primary** (installed, tested, integrated). The real-time provider becomes a future swap-in at the `voice.listen()` / `voice.say()` seams — both have stable signatures (`listen(settings) -> str`, `say(settings, text) -> (bool, str)`). No change to the orchestrator or UI is needed to swap providers later.

**Failure recovery:**
- Whisper sidecar down → `/api/voice/listen` returns `{"ok": false, "error": "voice sidecar not reachable"}`; UI shows error; text chat unaffected.
- TTS sidecar down → `say()` returns `(False, note)`; reply still shown in chat; sound only is lost (`voice.py:489`).
- Model unavailable → `ModelRouter` raises `NoModelAvailable`; orchestrator returns `AgentResult(success=False)` with guidance to start Ollama or add a key.

---

## 13. Recommended Implementation Sequence

**Phase 1 — Make Voice Mode usable (this audit's output):**
1. Create `scripts\whisper-serve.ps1` (sidecar launcher under Job Object).
2. Add echo guard to `POST /api/voice/listen`: check `speech_output.is_playing()`, call `stop()`, wait 500 ms tail decay, then `voice.listen()`.
3. Wire mic button to check `is_playing()` via `/api/voice/status` polling (already polls every 1s).
4. Test: click mic → speak → transcript → reply → TTS → button re-locks after tail. Verify no self-triggering with big speaker.

**Phase 2 — Improve conversational quality:**
5. Add interrupt button (call `SpeechOutput.stop()` during TTS playback) for barge-in.
6. Add output device selection (route TTS away from mic's speaker).
7. Add transcript pre-send review (edit/cancel before `send()`).
8. Add WebSocket/SSE for voice status push (replace 1s polling).

**Phase 3 — Natural conversation (future):**
9. Replace whisper batch with streaming STT; replace synchronous TTS with streaming audio.
10. Add wake-word / continuous VAD listening.
11. Evaluate real-time speech-to-speech provider as primary (per locked architecture).

---

## 14. Testing Requirements

| Test | File | Purpose |
|---|---|---|
| Mic signal level per device | Manual (PyAudio `peak()`) | Confirm index 8 is the working mic; document for `settings.toml` |
| Echo guard | `POST /api/voice/listen` while TTS playing | Verify mic does not open during speech; verify `stop()` interrupts |
| Tail decay | Measure time from TTS end to mic enable | Confirm 500 ms is sufficient for speaker decay |
| Sidecar auto-start | First click triggers `start_voice_sidecar()` | Verify whisper launches on port 8181 |
| End-to-end voice turn | Speak → transcript → reply → TTS | Verify full loop works with big speaker present |
| Existing test suite | `tests/` (197 passed, 1 pre-existing failure) | Confirm no regressions from voice changes |
| Turn serialization | Concurrent chat + voice | Verify `_turn_cond` prevents conflicts |

---

## 15. Finding Classification Summary

| ID | Severity | Finding | File |
|---|---|---|---|
| F1 | CRITICAL | No echo guard — mic opens during TTS; feedback loop with big speaker | `neon_server.py:881`, `speech_output.py:94` |
| F2 | CRITICAL | `scripts\whisper-serve.ps1` missing — sidecar cannot auto-start | `voice.py:656` (reference), file absent |
| F3 | HIGH | TTS playback not interruptible — no barge-in | `voice.py:477` (`winsound.PlaySound` synchronous) |
| F4 | HIGH | Blocking `listen()` can hold HTTP worker up to 60s+ | `neon_server.py:881`, `voice.py:224` |
| F5 | MEDIUM | No ML VAD / noise suppression — amplitude threshold only | `whisper_recorder.py:100-137` |
| F6 | MEDIUM | No continuous/wake-word listening — push-to-talk only | `whisper_recorder.py:237-379` |
| F7 | LOW | No output device selection — TTS always on default speaker | `voice.py:456-479` |
| F8 | LOW | No transcript pre-send review — auto-sends | `index.html:811-815` |
| F9 | INFORMATIONAL | All core audio infrastructure exists and is verified | `voice.py`, `whisper_recorder.py`, `tts_server_piper.py`, `speech_output.py` |

---

## 16. Recommended Next Step

**Do not begin Phase 1 implementation yet.** The audit is complete. The immediate next step is to switch to an implementation agent and:

1. **Create `scripts\whisper-serve.ps1`** (modeled on the existing `tts-serve.ps1` pattern with Windows Job Object cleanup).
2. **Add the echo guard** to `POST /api/voice/listen` in `neon_server.py`: check `speech_output.is_playing()`, call `stop()` if true, wait 500 ms tail decay, then call `voice.listen()`.
3. **Test end-to-end** with the big speaker: confirm Alan never hears his own TTS, and that the mic button correctly locks during speech.

This gives you a working "talk to Alan and hear him back" mode using the already-installed whisper + Piper pipeline, with the echo problem solved at the architectural level (mic never open while Alan talks) rather than relying on unreliable audio filtering.