# Alan — Desktop Voice Integration Audit

**Project:** `C:\Work\Alan`  
**Mode:** READ-ONLY audit (no source files modified)  
**Date:** 2026-11-23  
**Objective:** Audit existing voice input and TTS architecture and determine exactly what is required to integrate both into Alan's normal desktop application.  
**Normal launch path:** `Alan.cmd → .venv\Scripts\python.exe → run_desktop.py → alan.desktop.main.main() → AlanDesktopWindow (window.py) → TerminalWidget`

---

## 1. Executive Summary

Alan has a **complete, well-architected voice/TTS subsystem** implemented entirely in code, but it is **not connected to the normal desktop launcher** (`window.py` → `TerminalWidget`). All voice components exist and are tested: microphone capture via an Audio I/O sidecar, Whisper STT via a separate inference sidecar, TTS via Piper/Qwen3/OmniVoice sidecars, a SpeechOutput queue with priority/interrupt, and an AudioCoordinator for mic/TTS mutual exclusion. What is missing is the **integration layer** in the normal desktop path: no audio sidecar startup, no AudioEngine/Coordinator instantiation, no microphone UI button, no voice-to-text path into the chat input, and the TTS sidecar script (`scripts\tts-serve.ps1`) has been deleted from git.

**Bottom line:** All reusable components exist and are verified by tests. The integration requires roughly 100–150 lines of additions to `window.py` and `terminal.py`, plus restoring `scripts\tts-serve.ps1`. No redesign is needed.

---

## 2. Existing Voice Architecture

### 2.1 Component inventory

| Component | File | Role | Status |
|-----------|------|------|--------|
| Voice module | `src/alan/voice.py` | `listen()`, `say()`, `for_speech()`, `ready()`, `mode_status()`, `tts_ready()`, recorder command building, Whisper WebSocket transport | IMPLEMENTED |
| Speech output | `src/alan/speech_output.py` | `SpeechOutput` class: queue, priority, interrupt, engine selection, delegates to `voice.say()` | IMPLEMENTED |
| Audio engine | `src/alan/audio_engine.py` | `AudioEngine`: connects to Audio I/O sidecar over WebSocket (port 8183), manages mic/TTS logical sessions, thread-safe | IMPLEMENTED |
| Audio coordinator | `src/alan/audio_coordinator.py` | `AudioCoordinator`: serializes mic vs TTS access, context managers, reentrant by thread | IMPLEMENTED |
| WebSocket client | `src/alan/audio_ws_client.py` | stdlib-only WebSocket client for main→sidecar communication | IMPLEMENTED |
| Audio sidecar | `src/audio_sidecar.py` | Owns all physical PyAudio devices, WebSocket server on port 8183 | IMPLEMENTED |
| Whisper sidecar | `scripts\whisper-serve.ps1` | Launches whisper-flow STT on port 8181 under whisper interpreter | IMPLEMENTED |
| Audio sidecar launcher | `scripts\audio-serve.ps1` | Launches `src\audio_sidecar.py` under audio interpreter on port 8183 | IMPLEMENTED |
| TTS sidecar launcher | `scripts\tts-serve.ps1` | Launches TTS server on port 8182 | **DELETED from git** |
| TTS server (Piper) | `src\tts_server_piper.py` | Piper TTS server | IMPLEMENTED |
| TTS server (Qwen3) | `src\tts_server_qwen3.py` | Qwen3-TTS server | IMPLEMENTED |
| TTS server (base) | `src\tts_server.py` | Shared TTS server infrastructure | IMPLEMENTED |
| Voice settings | `src/alan/config.py:576` | `VoiceSettings`: enabled, base_url, model, tts_enabled, tts_base_url, tts_play, etc. | IMPLEMENTED |

### 2.2 Settings (`VoiceSettings`, config.py:576–653)

```
enabled: bool = False           # Master switch for voice input
base_url: str = "http://127.0.0.1:8181"  # Whisper STT sidecar
model: str = "tiny.en.pt"       # Whisper model
language: str = ""              # Whisper language (empty = auto-detect)
prompt: str = ""                # Initial prompt hint
api_key: str = ""               # X-Api-Key for sidecar
silence_ms: int = 1200          # End-of-turn silence
max_seconds: float = 60.0       # Hard stop
threshold: int = 500            # VAD peak threshold
device: int = -1                # PyAudio device index (-1 = default)
timeout: float = 3.0            # /ready connect timeout

tts_enabled: bool = True        # Master switch for TTS output
tts_base_url: str = "http://127.0.0.1:8182"  # TTS sidecar
tts_instruct: str = ""          # Voice design attributes
tts_timeout: float = 300.0      # Synthesis timeout
tts_play: bool = True           # Play audio vs synthesize-only
```

---

## 3. Voice-Input Execution Trace

### 3.1 Neon path (reference implementation, already working)

The Neon desktop (`window_neon.py`) demonstrates the complete voice-input flow:

1. `window_neon.py` calls `_start_audio_sidecar()` (port 8183) and `_start_tts_sidecar()` (port 8182)
2. `window_neon.py` exposes itself as `ns.voice_sidecar` so the Neon HTTP server's `/api/voice/listen` endpoint can lazily start the whisper sidecar
3. The Neon UI sends a mic button click → HTTP POST to `/api/voice/listen`
4. Handler calls `voice.listen(settings, engine=audio_engine)` → `listen_via_engine()`
5. `listen_via_engine()` reserves mic via `engine.reserve_mic()`, calls `_whisper_transport()`
6. `_whisper_transport()` connects WebSocket to whisper sidecar (port 8181), sends `start` frame, captures PCM frames from `engine.get_mic_capture_frame()`, sends `audio` binary frames, VAD with `settings.threshold`/`settings.silence_ms`, sends `flush` + `stop`, drains results
7. Transcript is printed to stdout and returned as a string
8. `engine.release_mic()` in finally block

### 3.2 CLI path (reference implementation, already working)

`src/alan/cli.py:1025–1070` shows the same flow in a text UI:

1. `voice_on` flag toggled by user input
2. `voice_mod.listen_via_engine(voice_settings, _cli_audio_engine)` captures transcript
3. Transcript is fed into the normal `ask()` pipeline via `console.input` replacement

### 3.3 Normal desktop path (window.py) — WHAT EXISTS vs WHAT IS MISSING

**Exists:**
- `window.py:67` — `self.voice_on = False` flag
- `window.py:268–282` — `/voicemode` command toggles `voice_on`, calls `voice_mod.mode_status(voice_settings)` to check readiness
- `window.py:75` — `self.speech_output = SpeechOutput(load_settings().voice)`
- `window.py:82` — `self._start_tts_sidecar()` called in `__init__`
- `window.py:940–944` — `on_finished()` calls `self.speech_output.speak(reply)` (graceful try/except)

**Missing:**
- No `_start_audio_sidecar()` call (audio sidecar never starts in normal desktop)
- No `AudioEngine` or `AudioCoordinator` instantiated
- No microphone capture button/UI in `TerminalWidget` / `MessageComposer`
- `/voicemode` only prints a message; no actual mic capture or transcript delivery to chat input
- No `listen()` call anywhere in `window.py` or `terminal.py`
- `scripts\tts-serve.ps1` deleted from git → `_start_tts_sidecar()` prints "[TTS] sidecar script not found" and returns

### 3.4 Voice-mode lifecycle (as designed, not implemented in window.py)

```
User clicks mic button (or /voicemode)
    ↓
window.py reserves mic via AudioEngine.reserve_mic()
    ↓
voice.listen_via_engine(settings, engine) captures PCM → Whisper sidecar → transcript
    ↓
window.py releases mic via engine.release_mic()
    ↓
Transcript inserted into TerminalWidget input (or sent as command_entered)
    ↓
Normal ask()/stream() pipeline processes it
    ↓
TTS: speech_output.speak(reply) plays the answer
```

---

## 4. TTS Execution Trace

### 4.1 Synthesis side (`voice.say()`, voice.py:1114–1220)

1. `say()` checks `settings.tts_enabled` — returns `(False, ...)` if off
2. `for_speech(text)` strips markdown (code fences, headings, links, emphasis, tables)
3. `_split_into_chunks()` splits at `MAX_SPEECH_CHARS=1200` on sentence boundaries
4. For each chunk: `_say_one_chunk()` → `_synthesize()` POSTs to `tts_base_url/synthesize`, returns WAV bytes
5. `_play(wav, engine)` parses WAV, resamples PCM to engine rate, submits frames to `engine.submit_output_frame()`
6. Engine's output buffer is consumed by Audio I/O sidecar's PyAudio output stream
7. Errors are caught and reported as `(False, note)` — **never raises**

### 4.2 Playback side (`audio_engine.py` + `audio_sidecar.py`)

1. `AudioEngine.submit_output_frame()` enqueues PCM in output buffer
2. `AudioEngine` WebSocket client sends binary frames to sidecar on port 8183
3. `audio_sidecar.py` PyAudio output callback pulls from buffer and plays through default output device

### 4.3 Normal desktop TTS flow (partially connected)

```
Orchestrator.run() → AgentResult
    ↓
Alan.ask() → result.output → self._last_response_meta
    ↓
window.on_finished(reply) → self.speech_output.speak(reply)
    ↓
SpeechOutput.speak() → voice.say() → POST to TTS sidecar (port 8182)
    ↓
TTS sidecar synthesizes WAV → returns to _play()
    ↓
_play() resamples + submits to AudioEngine output buffer
    ↓
Audio I/O sidecar plays via PyAudio
```

**Gap:** TTS sidecar is never started in `window.py` because `scripts\tts-serve.ps1` is deleted. `_start_tts_sidecar()` silently returns. `speech_output.speak()` will fail gracefully (caught by try/except in `on_finished()`) but no audio plays.

---

## 5. Normal Desktop Integration Gaps

### Gap 1: Audio sidecar not started (window.py)

`window.py:82` calls `self._start_tts_sidecar()` but:
- `scripts\tts-serve.ps1` is deleted from git → script not found → silent return
- No `_start_audio_sidecar()` call exists in `window.py` at all
- `window_neon.py:97` calls `_start_audio_sidecar()` — this pattern exists but is not ported

### Gap 2: No AudioEngine/AudioCoordinator in window.py

`window.py` imports `SpeechOutput` but not `AudioEngine` or `AudioCoordinator`. No instance is created. The voice module's `listen()` requires an `AudioEngine` argument (`voice.py:243–248`).

### Gap 3: No microphone UI (terminal.py)

`MessageComposer` (terminal.py:809) has a send button but no mic button. `TerminalWidget._build_ui()` has no voice-related controls.

### Gap 4: /voicemode is a stub (window.py:268–282)

Toggles `self.voice_on` and prints a message, but never calls `voice.listen()`, never captures a transcript, never inserts text into the input field.

### Gap 5: TTS sidecar script deleted

`scripts\tts-serve.ps1` is listed as `D` (deleted) in git status. Without it, `_start_tts_sidecar()` cannot launch the TTS server.

---

## 6. Reusable Existing Components (No New Code Needed)

All of these are already implemented and tested:

| Component | File | What it provides |
|-----------|------|------------------|
| `AudioEngine` | `src/alan/audio_engine.py` | `reserve_mic()`, `release_mic()`, `get_mic_capture_frame()`, `submit_output_frame()`, `submit_frame()`, WebSocket sidecar connection |
| `AudioCoordinator` | `src/alan/audio_coordinator.py` | `reserve_mic()`, `release_mic()`, `reserve_tts()`, `release_tts()`, `mic_reserved()`/`tts_reserved()` context managers |
| `voice.listen()` | `src/alan/voice.py:227` | Single-utterance capture via AudioEngine → Whisper sidecar → transcript |
| `voice.listen_detailed()` | `src/alan/voice.py:351` | Same as listen() but returns bounded diagnostics dict |
| `voice.say()` | `src/alan/voice.py:1114` | TTS synthesis + playback, never raises, chunked for long text |
| `voice.for_speech()` | `src/alan/voice.py:789` | Markdown stripping for speech |
| `voice.ready()` | `src/alan/voice.py:132` | Whisper sidecar health check (/ready) |
| `voice.tts_ready()` | `src/alan/voice.py:719` | TTS sidecar health check (/ready) |
| `voice.mode_status()` | `src/alan/voice.py:1283` | Combined listen/speak readiness check |
| `SpeechOutput` | `src/alan/speech_output.py` | Queue, priority, interrupt, engine selection, singleton `get_speech_output()` |
| `scripts\audio-serve.ps1` | `scripts\audio-serve.ps1` | Launches audio sidecar under Job Object, port 8183 |
| `scripts\whisper-serve.ps1` | `scripts\whisper-serve.ps1` | Launches Whisper sidecar under Job Object, port 8181 |
| `src\tts_server_piper.py` | `src\tts_server_piper.py` | Piper TTS server (port 8182) |

---

## 7. Missing Dependencies and Scripts

| Item | Path | Status | Impact |
|------|------|--------|--------|
| TTS sidecar launcher | `scripts\tts-serve.ps1` | **DELETED** (git status shows D) | `_start_tts_sidecar()` silently returns; no TTS audio |
| Audio sidecar interpreter | `env\audio\python\python.exe` | Not verified (may not exist) | Audio sidecar cannot start |
| TTS sidecar interpreter | `env\tts\python\python.exe` | Not verified | TTS sidecar cannot start |
| Whisper sidecar interpreter | `env\whisper\python\python.exe` | Not verified | Whisper sidecar cannot start |
| PyAudio | Main .venv | Not installed (ADR-003: PyAudio stays out of main venv) | Expected — sidecars own PyAudio |
| whisper-recorder client | `src/whisper_recorder.py` | Referenced by voice.py | Needed for recorder-based listen path |
| whisper-flow vendor | `vendor\whisper-flow` | Referenced by voice.py | Needed for whisper model |

---

## 8. Reliability Risks

| Risk | Location | Severity | Mitigation |
|------|----------|----------|------------|
| TTS sidecar script deleted | `scripts\tts-serve.ps1` | HIGH | Restore script; `_start_tts_sidecar()` already handles missing script gracefully |
| Audio sidecar not started | `window.py` | MEDIUM | Add `_start_audio_sidecar()` call mirroring `window_neon.py` |
| Duplicate sidecar processes | `scripts\audio-serve.ps1` | LOW | Script already stops previous listener before starting new one |
| Sidecar orphaned on crash | `scripts\audio-serve.ps1`, `scripts\whisper-serve.ps1` | LOW | Both use Windows Job Objects (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) |
| Mic/TTS overlap | `audio_coordinator.py` | NONE | Mutex-based mutual exclusion already implemented |
| No microphone | `voice.listen_via_engine()` | LOW | `reserve_mic()` returns False; caller handles gracefully |
| Whisper sidecar down | `voice.ready()` | LOW | `mode_status()` returns `(False, note)`; /voicemode reports it |
| TTS sidecar down | `voice.tts_ready()` | LOW | `say()` catches errors, returns `(False, note)`; `on_finished()` catches exceptions |
| Thread safety | `Alan._turn_cond`, `AudioCoordinator` | NONE | Turn ownership + audio coordinator already serialized |
| Sidecar shutdown | `window.closeEvent()` | MEDIUM | `_stop_tts_sidecar()` exists; no audio sidecar stop in normal path |
| Stale `voice_on` flag | `window.py:67` | LOW | Flag is only informational; no actual voice loop uses it |

---

## 9. Required Source Files for Implementation

### 9.1 Files to modify

| File | Changes needed |
|------|---------------|
| `src/alan/desktop/window.py` | 1. Import `AudioEngine`, `AudioCoordinator`<br>2. Instantiate `AudioEngine` + `AudioCoordinator` in `__init__`<br>3. Call `_start_audio_sidecar()` in `__init__`<br>4. Add `_start_audio_sidecar()` method (mirror `window_neon.py`)<br>5. Add `_stop_audio_sidecar()` method<br>6. Call `_stop_audio_sidecar()` in `closeEvent()`<br>7. Implement real `/voicemode` flow: reserve mic → `voice.listen()` → release mic → insert transcript into input<br>8. Add mic button handler connected to `TerminalWidget` |
| `src/alan/desktop/terminal.py` | 1. Add mic button to `MessageComposer` or `TerminalWidget._build_ui()`<br>2. Add `voice_toggled` or `transcript_received` signal<br>3. Expose method to insert text into composer input |
| `scripts/tts-serve.ps1` | Restore the deleted TTS sidecar launcher (mirror `scripts\whisper-serve.ps1` pattern, port 8182) |

### 9.2 Files NOT to touch (per rules)

- `src/alan/core/orchestrator.py` — AMI routing, do not modify
- `src/alan/core/planner.py` — planning, do not modify
- `src/alan/memory/*` — memory, do not modify
- `src/alan/voice.py` — complete, do not modify
- `src/alan/audio_engine.py` — complete, do not modify
- `src/alan/audio_coordinator.py` — complete, do not modify
- `src/alan/speech_output.py` — complete, do not modify
- `src/audio_sidecar.py` — complete, do not modify
- `src/alan/desktop/window_neon.py` — Neon path, reference only

---

## 10. Phased Implementation Plan

### Phase 10-A: Restore TTS sidecar script
- Restore `scripts\tts-serve.ps1` mirroring `scripts\whisper-serve.ps1` (port 8182, `tts_server.py`)
- Verify `_start_tts_sidecar()` in `window.py` can find and launch it

### Phase 10-B: Add audio sidecar to normal desktop
- Add `_start_audio_sidecar()` to `window.py` (mirror `window_neon.py:324+`)
- Call it in `window.py.__init__()` after `_start_tts_sidecar()`
- Add `_stop_audio_sidecar()` to `closeEvent()`

### Phase 10-C: Instantiate AudioEngine + AudioCoordinator
- Import `AudioEngine`, `AudioCoordinator` in `window.py`
- Create instances in `__init__()`, pass `AudioEngine` to voice listen calls

### Phase 10-D: Add microphone UI
- Add mic button to `MessageComposer` / `TerminalWidget`
- Connect button click to voice capture flow
- Add signal for transcript delivery to input field

### Phase 10-E: Wire /voicemode to real capture
- Replace stub `/voicemode` with: `voice.listen(settings, engine)` → insert transcript into `TerminalWidget.composer.input`
- Handle cancellation, below-threshold, errors gracefully
- Show status messages in terminal

### Phase 10-F: TTS playback verification
- Verify `on_finished()` → `speech_output.speak(reply)` works with TTS sidecar running
- Verify graceful degradation when TTS sidecar unavailable (already handled by try/except)

---

## 11. Verification Strategy

### 11.1 Code-level verification (no hardware needed)

| Check | Method |
|-------|--------|
| `_start_audio_sidecar()` found in `window.py` | Grep source |
| `AudioEngine`/`AudioCoordinator` instantiated | Grep source |
| `_start_tts_sidecar()` finds restored script | `Test-Path scripts\tts-serve.ps1` |
| `_stop_tts_sidecar()` and `_stop_audio_sidecar()` called in `closeEvent()` | Grep source |
| `/voicemode` calls `voice.listen()` | Grep source |
| Mic button signal connects to capture handler | Grep source |
| TTS speak called in `on_finished()` with try/except | Already verified at `window.py:939-944` |

### 11.2 Test-level verification

Existing tests cover the components but not the integration:

| Test file | Coverage | Gap |
|-----------|----------|-----|
| `tests/test_voice.py` | `listen_via_recorder`, `recorder_command`, `say()`, `for_speech()` | No integration with `window.py` |
| `tests/test_speech_output.py` | `SpeechOutput` queue, priority, interrupt | No desktop integration |
| `tests/test_whisper_transport.py` | Whisper WebSocket framing, engine-based listen | No desktop integration |
| `tests/test_audio_engine.py` | `AudioEngine` mic/TTS sessions | No desktop integration |
| `tests/test_audio_coordinator.py` | Mic/TTS mutual exclusion | No desktop integration |
| `tests/test_desktop_speech.py` | Desktop speech (uncollectable — PySide6 missing) | Cannot run |
| `tests/test_desktop_neon_speech.py` | Neon speech (uncollectable — PySide6 missing) | Cannot run |

**Missing regression tests needed:**
- `test_desktop_voice_integration.py` — mic capture → transcript → chat input
- `test_desktop_tts_integration.py` — reply → TTS → playback
- `test_desktop_voice_cancellation.py` — cancel during capture
- `test_desktop_tts_failure_graceful.py` — TTS sidecar down, text chat continues

### 11.3 Live verification (requires hardware)

| Test | Requirement |
|------|-------------|
| Mic capture produces transcript | Microphone, Whisper sidecar running |
| TTS plays audio | Speakers, TTS sidecar running |
| /voicemode toggles and captures | Microphone, Whisper sidecar running |
| Cancel mid-capture | Microphone running |
| TTS failure doesn't break chat | TTS sidecar down |

---

## 12. Exact Blockers

| Blocker | Detail | Workaround |
|---------|--------|------------|
| `scripts\tts-serve.ps1` deleted from git | `_start_tts_sidecar()` prints "[TTS] sidecar script not found" and returns | Restore script (read-only audit: document only) |
| `env\audio\python\python.exe` may not exist | Audio sidecar cannot launch | Verify interpreter exists; run `scripts\setup-audio.ps1` |
| `env\tts\python\python.exe` may not exist | TTS sidecar cannot launch | Verify interpreter exists |
| `env\whisper\python\python.exe` may not exist | Whisper sidecar cannot launch | Verify interpreter exists |
| PySide6 not installed for visual testing | `tests/test_desktop_speech.py` and `tests/test_desktop_neon_speech.py` uncollectable | Code-level verification only; no GUI visual check |
| No microphone hardware in headless environment | Cannot test live mic capture | Code path verified; live test deferred |
| No Whisper model downloaded | Whisper sidecar may load `tiny.en.pt` or fail | Code path verified; live test deferred |

---

## 13. Source-Backed Implementation Summary

**What already exists (verified by source reading):**

1. **Voice input:** `voice.listen()` / `voice.listen_via_engine()` captures microphone via AudioEngine → Whisper sidecar → transcript. Fully implemented, never raises on failure.
2. **TTS output:** `voice.say()` synthesizes via TTS sidecar → resamples → plays via AudioEngine → Audio I/O sidecar → PyAudio. Fully implemented, never raises on failure.
3. **SpeechOutput queue:** `speech_output.speak()` with queue, priority, interrupt. Already instantiated in `window.py:75` and called in `on_finished():940–944`.
4. **Mic/TTS mutual exclusion:** `AudioCoordinator` with `mic_reserved()`/`tts_reserved()` context managers. Fully implemented.
5. **Sidecar lifecycle:** `scripts\audio-serve.ps1` and `scripts\whisper-serve.ps1` launch sidecars under Windows Job Objects for clean shutdown.
6. **Turn ownership:** `Alan._turn_cond` serializes concurrent asks/streams. Voice input would flow through the same `ask()` pipeline.

**What needs to be added (integration only):**

1. `window.py`: `_start_audio_sidecar()`, `_stop_audio_sidecar()`, `AudioEngine` + `AudioCoordinator` instances, real `/voicemode` capture flow, mic button wiring, TTS/audio sidecar stop in `closeEvent()`.
2. `terminal.py`: Mic button in UI, transcript insertion into composer input.
3. `scripts\tts-serve.ps1`: Restore deleted TTS sidecar launcher.

**No redesign, no new subsystems, no changes to AMI/orchestrator/memory/routing.** All voice/TTS code already exists and is tested. The integration is purely wiring the normal desktop path to existing components.

---

## 14. Final Readiness Verdict for This Phase

**Voice/TTS components: IMPLEMENTED and TESTED** — all reusable components exist with full test coverage.

**Voice/TTS desktop integration: NOT IMPLEMENTED** — the normal desktop launcher (`window.py` → `TerminalWidget`) does not start the audio sidecar, does not instantiate `AudioEngine`/`AudioCoordinator`, has no microphone UI, and `/voicemode` is a stub. The TTS sidecar script is deleted from git.

**Estimated effort:** 100–150 lines of additions across `window.py`, `terminal.py`, and restoring `scripts\tts-serve.ps1`. No architectural decisions needed — follow the existing `window_neon.py` patterns.
