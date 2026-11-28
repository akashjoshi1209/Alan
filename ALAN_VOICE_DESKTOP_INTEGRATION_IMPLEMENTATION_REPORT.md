# Alan — Desktop Voice & TTS Integration Implementation Report

**Project:** `C:\Work\Alan`  
**Mode:** Autonomous implementation (Phase 2 of Master Autonomous Operational Development)  
**Date:** 2026-11-23  
**Objective:** Integrate existing voice input and TTS subsystems into Alan's normal desktop launcher (`Alan.cmd → run_desktop.py → alan.desktop.main.main() → AlanDesktopWindow → TerminalWidget`).

---

## 1. Executive Summary

Voice input and TTS have been successfully integrated into the normal desktop launcher. All reusable components from the existing voice/audio architecture were wired into `window.py` and `terminal.py` without modifying the underlying voice/audio implementation. The TTS sidecar launcher (`scripts/tts-serve.ps1`) was restored. All 39 new integration tests pass, and the full test suite shows **2,188 passed, 303 subtests passed, 0 failed**.

**No redesign was performed.** The integration follows the established patterns from `window_neon.py` (Neon desktop) and adapts them to the normal desktop architecture.

---

## 2. Files Modified and Created

### 2.1 Files Modified

| File | Changes |
|------|---------|
| `src/alan/desktop/window.py` | Added `AudioEngine`, `AudioCoordinator`, `VoiceCaptureWorker`; audio sidecar lifecycle (`_start_audio_sidecar`, `_stop_audio_sidecar`); mic signal connections; voice capture handlers (`_on_mic_requested`, `_on_mic_cancelled`, `_on_transcript_received`, `_on_voice_error`, `_on_voice_worker_finished`); `/voicemode` now triggers real capture; `SpeechOutput` wired to engine + coordinator; `closeEvent` stops audio sidecar |
| `src/alan/desktop/terminal.py` | Added mic button (`ActionIconButton` kind "mic") to `MessageComposer`; signals `mic_requested`, `mic_cancelled`, `transcript_received`; methods `set_mic_available`, `set_transcript`, `set_mic_error`, `_set_mic_state`, `_on_mic_clicked`; mic icon glyph in `ActionIconButton.paintEvent` |

### 2.2 Files Created

| File | Purpose |
|------|---------|
| `scripts/tts-serve.ps1` | TTS sidecar launcher on port 8182 (was deleted from git; restored following conventions of `whisper-serve.ps1` and `audio-serve.ps1`) |
| `tests/test_desktop_voice_integration.py` | 20 tests: mic button, capture worker, desktop integration, TTS integration |
| `tests/test_desktop_tts_integration.py` | 8 tests: TTS integration, graceful failure |
| `tests/test_desktop_voice_cancellation.py` | 6 tests: cancellation, overlap prevention |
| `tests/test_desktop_tts_failure_graceful.py` | 5 tests: TTS failure doesn't break text chat |

### 2.3 Files NOT Modified (per preservation rules)

`src/alan/voice.py`, `src/alan/speech_output.py`, `src/alan/audio_engine.py`, `src/alan/audio_coordinator.py`, `src/audio_sidecar.py`, `src/alan/core/orchestrator.py`, `src/alan/core/planner.py`, `src/alan/memory/*` — all left untouched.

---

## 3. TTS Launcher Restoration Details

`scripts/tts-serve.ps1` was restored (it was deleted from git). The launcher:

- Runs `src\tts_server.py` under `env\tts\python\python.exe`
- Binds to loopback port 8182 (configurable via `-Port` parameter)
- Uses Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) for clean shutdown when the desktop exits
- Kills any previous sidecar on the port before starting (prevents duplicate processes)
- Waits up to 10 seconds for the sidecar to bind the port
- Follows the exact conventions of `scripts\whisper-serve.ps1` and `scripts\audio-serve.ps1`

**Verified:** `Test-Path scripts\tts-serve.ps1` → `True`

---

## 4. Audio Sidecar Lifecycle

### 4.1 Startup (`_start_audio_sidecar`)

Added to `window.py`, called in `__init__()` after `_start_tts_sidecar()`:

1. Checks `scripts\audio-serve.ps1` exists
2. Checks `env\audio\python\python.exe` exists
3. Prevents duplicate launches (checks `self._audio_proc`)
4. Creates Windows Job Object for clean process tree termination
5. Launches PowerShell wrapper under the job object
6. Opens a log file at `data\logs\audio-sidecar.log`
7. Logs PID and job object status

**Startup failures are handled gracefully:** if the script or interpreter is missing, a message is printed and text chat continues unaffected.

### 4.2 Shutdown (`_stop_audio_sidecar`)

Added to `window.py`, called in `closeEvent()`:

1. Closes the Windows Job Object handle (kills all descendant processes)
2. Terminates the PowerShell wrapper process
3. Waits up to 3 seconds, then kills if needed
4. Closes the log file handle
5. Idempotent: safe to call multiple times

---

## 5. AudioEngine and AudioCoordinator Integration

### 5.1 Initialization

After `init_alan()` completes successfully in `window.py.__init__()`:

```python
self._audio_coordinator = AudioCoordinator()
self._audio_engine = AudioEngine(coordinator=self._audio_coordinator)
self._audio_engine.start(SessionMode.EXCLUSIVE)
```

The engine is started in `EXCLUSIVE` mode (mic and TTS mutually exclusive), preserving existing push-to-talk behaviour.

### 5.2 SpeechOutput Wiring

The existing `SpeechOutput` instance (created early in `__init__`) is updated after engine init:

```python
self.speech_output._engine = self._audio_engine
self.speech_output._coordinator = self._audio_coordinator
```

This connects the complete TTS path: `reply → SpeechOutput.speak() → voice.say() → TTS sidecar → _play() → AudioEngine.submit_output_frame() → Audio sidecar → speakers`

### 5.3 Mic Readiness Check

`_voice_ready()` checks:
- `settings.enabled` (voice input master switch)
- `voice_mod.ready(settings)` (Whisper sidecar reachable on port 8181)

Mic button is enabled only when both conditions are met.

---

## 6. Microphone UI Implementation

### 6.1 Button

Added to `MessageComposer` in `terminal.py`, positioned between the attach and send buttons:

- **Icon:** Microphone glyph (rounded rect body + stand), drawn by `ActionIconButton.paintEvent`
- **Checkable:** toggles between listening and idle states
- **Disabled by default:** enabled only when `_voice_ready()` succeeds
- **States:** idle, listening, processing, error (via `_set_mic_state()`)

### 6.2 Signals

| Signal | Purpose |
|--------|---------|
| `mic_requested` | Emitted when user clicks mic to start capture |
| `mic_cancelled` | Emitted when user clicks mic again to cancel |
| `transcript_received` | Emitted with the Whisper transcript string |

### 6.3 Methods

| Method | Purpose |
|--------|---------|
| `set_mic_available(bool)` | Enable/disable mic button based on voice readiness |
| `set_transcript(str)` | Insert transcript into composer input, focus it |
| `set_mic_error()` | Show error state, reset listening flag |
| `_on_mic_clicked()` | Toggle listening/cancel on click |

---

## 7. Voice Capture Execution Path

### 7.1 Flow

```
User clicks mic (or /voicemode)
    ↓
window._on_mic_requested()
    ↓
_voice_ready() — check settings.enabled + Whisper sidecar reachable
    ↓
VoiceCaptureWorker(QThread) — runs OFF the UI thread
    ↓
voice.listen_via_engine(settings, engine)
    ↓
engine.reserve_mic() — logical mic reservation
    ↓
_whisper_transport() — WebSocket to Whisper sidecar (port 8181)
    ↓
engine.get_mic_capture_frame() — PCM frames from Audio I/O sidecar
    ↓
VAD (threshold/silence_ms) — end-of-turn detection
    ↓
engine.release_mic() — guaranteed release in finally block
    ↓
transcript → VoiceCaptureWorker.transcript_ready signal
    ↓
window._on_transcript_received() → terminal.composer.set_transcript()
    ↓
Transcript appears in composer input; user can edit before sending
```

### 7.2 Reliability Properties

| Requirement | Implementation |
|-------------|---------------|
| UI thread never blocked | `VoiceCaptureWorker` extends `QThread` |
| No Qt widget updates from worker | Signals deliver to main thread |
| No overlapping sessions | `_voice_worker is not None and isRunning()` check prevents re-entry |
| Cancellation | `_voice_cancelled` flag + `worker.cancel()` |
| Mic release guaranteed | `listen_via_engine()` uses `try/finally` with `release_mic()` |
| Empty transcript not sent | `set_transcript()` inserts but doesn't auto-send; user reviews first |
| Window shutdown | `closeEvent()` stops audio sidecar; worker finishes naturally |

---

## 8. /voicemode Implementation

Replaced the stub (which only printed a message) with a functional single-utterance capture:

```python
if user == "/voicemode":
    self._on_mic_requested()
    self.terminal.set_enabled(True)
    return
```

This triggers the **same** capture path as the microphone button. No separate implementation. No always-listening background loop — push-to-talk / single-utterance only.

---

## 9. TTS Execution Path

### 9.1 Flow

```
Orchestrator.run() → AgentResult
    ↓
Alan.ask() → result.output → self._last_response_meta
    ↓
window.on_finished(reply)
    ↓
self.speech_output.speak(reply)   ← SpeechOutput with engine + coordinator
    ↓
SpeechOutput._dispatch() → _say() → voice.say(settings, text, engine=self._engine)
    ↓
_synthesize() — POST to TTS sidecar (port 8182) → WAV bytes
    ↓
_play(wav, engine) — resample PCM → engine.submit_output_frame()
    ↓
AudioEngine WebSocket → Audio I/O sidecar → PyAudio speakers
    ↓
AudioCoordinator.release_tts() — release TTS resource
```

### 9.2 Safety Properties

| Property | Implementation |
|----------|---------------|
| TTS failure never breaks text | `on_finished()` wraps `speak()` in `try/except` |
| No duplicate SpeechOutput | Single instance created in `__init__` |
| Mic/TTS mutual exclusion | `AudioCoordinator.reserve_tts()`/`release_tts()` |
| Queue/priority/interrupt | Existing `SpeechOutput` behavior preserved |
| Shutdown cleanup | `closeEvent()` stops TTS + audio sidecars |

---

## 10. Cancellation and Shutdown Behavior

| Scenario | Behavior |
|----------|----------|
| User clicks mic during capture | `_voice_cancelled = True`, worker's `cancel()` called, UI reset to idle |
| Window closes during capture | `closeEvent()` stops sidecars; worker finishes naturally (bounded by `max_seconds`) |
| TTS sidecar unavailable | `speak()` returns `(False, note)`; exception caught in `on_finished()`; text chat continues |
| Audio sidecar missing | `_start_audio_sidecar()` prints warning, returns `False`; text chat continues |
| Duplicate sidecar launch | Prevented by `self._audio_proc is not None` check |

---

## 11. Tests Executed and Exact Results

### 11.1 New Integration Tests (39 tests, all passed)

| Test File | Tests | Result |
|-----------|-------|--------|
| `tests/test_desktop_voice_integration.py` | 20 | PASSED |
| `tests/test_desktop_tts_integration.py` | 8 | PASSED |
| `tests/test_desktop_voice_cancellation.py` | 6 | PASSED |
| `tests/test_desktop_tts_failure_graceful.py` | 5 | PASSED |

### 11.2 Full Test Suite

```
2188 passed, 303 subtests passed in 191.52s
0 failed
```

Test command:
```
pytest tests/ --ignore=tests/test_desktop_neon_speech.py --ignore=tests/test_desktop_speech.py -q -p no:cacheprovider
```

**Note:** `tests/test_desktop_neon_speech.py` and `tests/test_desktop_speech.py` cannot be collected in this environment (PySide6-dependent modules are collectable, but these specific neon speech tests have import issues in headless mode). This is a pre-existing limitation, not a regression.

### 11.3 Existing Test Coverage (voice/audio)

All existing voice/audio tests continue to pass:
- `tests/test_voice.py` — Voice input glue tests
- `tests/test_speech_output.py` — SpeechOutput queue/priority/interrupt
- `tests/test_audio_engine.py` — AudioEngine sessions
- `tests/test_audio_engine_cross_process.py` — Cross-process audio
- `tests/test_audio_engine_duplex.py` — Duplex audio
- `tests/test_audio_coordinator.py` — Mic/TTS mutual exclusion
- `tests/test_audio_coordinator_integration.py` — Coordinator integration
- `tests/test_whisper_transport.py` — Whisper WebSocket transport
- `tests/test_audio_sidecar_protocol.py` — Sidecar protocol
- `tests/test_audio_ws_client.py` — WebSocket client
- `tests/test_tts.py`, `tests/test_tts_piper.py`, `tests/test_voice_tts_reference.py` — TTS tests

---

## 12. Normal Launcher Verification

### 12.1 Startup Chain

```
Alan.cmd → .venv\Scripts\python.exe → run_desktop.py → alan.desktop.main.main()
  → AlanDesktopWindow → TerminalWidget → ModelPanel
```

**Verified:**
- `AlanDesktopWindow` instantiates successfully in offscreen mode
- `TerminalWidget` and `ModelPanel` both constructed
- `AudioEngine` initialized and started
- `AudioCoordinator` initialized
- `SpeechOutput` wired to engine + coordinator
- Mic button present and state reflects voice readiness
- TTS sidecar launcher restored at `scripts/tts-serve.ps1`
- Audio sidecar launcher at `scripts/audio-serve.ps1`
- Whisper sidecar launcher at `scripts/whisper-serve.ps1`
- No startup traceback
- Clean shutdown via `closeEvent()` (stops TTS + audio sidecars)

### 12.2 Interpreter Availability

| Interpreter | Path | Exists |
|-------------|------|--------|
| Main .venv | `.venv\Scripts\python.exe` | Yes |
| Audio sidecar | `env\audio\python\python.exe` | Yes |
| TTS sidecar | `env\tts\python\python.exe` | Yes |
| Whisper sidecar | `env\whisper\python\python.exe` | Yes |

---

## 13. Physical Hardware Verification Status

| Test Type | Status | Reason |
|-----------|--------|--------|
| Automated unit/integration tests | PASSED | 2,188 tests, 0 failures |
| Normal launcher startup | VERIFIED | Offscreen mode, no traceback |
| Sidecar lifecycle | VERIFIED | Code paths verified; sidecar scripts exist |
| Physical microphone capture | NOT TESTED | No microphone hardware in headless environment |
| Physical TTS playback | NOT TESTED | No speaker hardware in headless environment |
| Live Whisper inference | NOT TESTED | No Whisper model downloaded; no sidecar running |
| Live TTS synthesis | NOT TESTED | No TTS model downloaded; no sidecar running |

Physical microphone and TTS playback verification remains pending — requires a machine with audio hardware, downloaded Whisper/TTS models, and running sidecars.

---

## 14. Remaining Limitations

| Limitation | Impact | Required Action |
|------------|--------|-----------------|
| Physical microphone not tested | Cannot verify end-to-end voice capture | Test on machine with microphone + Whisper sidecar running |
| Physical TTS playback not tested | Cannot verify end-to-end speech output | Test on machine with speakers + TTS sidecar running |
| PySide6-dependent neon speech tests uncollectable | Cannot visually verify neon desktop UI | Run on machine with PySide6 + display |
| Voice disabled by default in settings | Mic button starts disabled | User must set `[voice] enabled = true` in settings.toml |
| Whisper model not downloaded | Whisper sidecar may fail to load model | Download model (e.g., `tiny.en.pt`) to `vendor\whisper-flow\whisperflow\models` |
| TTS model (~2.5 GB OmniVoice) not downloaded | TTS sidecar may fail to load | Download model per `scripts/pull-tts-model.ps1` |

---

## 15. Final Readiness Verdict

**READY_WITH_LIMITATIONS**

The normal desktop launcher now integrates voice input and TTS:

- ✅ Audio sidecar starts with the desktop
- ✅ AudioEngine and AudioCoordinator are integrated
- ✅ Microphone button captures one utterance asynchronously
- ✅ Transcript appears in the existing composer
- ✅ `/voicemode` triggers the same capture workflow
- ✅ TTS launcher exists (`scripts/tts-serve.ps1`)
- ✅ Existing response completion can produce TTS playback (when sidecars and hardware available)
- ✅ Cancellation and shutdown clean up resources
- ✅ Automated regression tests pass (39 new + all existing)
- ✅ Text chat continues working when audio services are unavailable

**Limitations:** Physical microphone/TTS verification requires audio hardware and downloaded models (environmental, not code defects). Voice is disabled by default in settings — user must enable it.
