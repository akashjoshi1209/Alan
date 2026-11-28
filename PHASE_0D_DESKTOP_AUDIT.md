# PHASE_0D — DESKTOP UI AUDIT (READ-ONLY AUDIT)

**Status:** Complete — verified against source code  
**Date:** 2026-11-20  
**Classification:** INFORMATIONAL  
**Restriction:** READ-ONLY. No source modified.

---

## 1. Current UI Architecture

| Surface | Framework | Entry Point | Port | Status |
|---|---|---|---|---|
| Neon web UI | PySide6 + QWebEngineView + HTML/JS | `run_desktop_neon.py` → `AlanNeonWindow` | 8767 | Existing (daily driver) |
| Tk desktop | tkinter | `run_desktop_tk.py` → `AlanWindow` | N/A | Existing |
| CLI (terminal) | Rich | `python -m alan chat` | N/A | Existing |

**Active shortcut** (verified): `Alan.lnk` → `.venv\Scripts\python.exe run_desktop_neon.py`, workdir `C:\work\Alan`. Neon is the daily-driver desktop.

---

## 2. Neon Web UI (`resources\neon\index.html`)

**Tech:** Single HTML file (~58 KB), embedded CSS + vanilla JavaScript. No framework (no React/Vue). Served by `ThreadingHTTPServer` on `127.0.0.1:8767`.

**Key UI elements:**
- `.composer` — message input area with textarea, attach button, send button (line 78-91)
- `sendBtn` — sends message via `fetch("/api/chat")` (line 756, 837-868)
- `attachBtn` / `fileInput` — image attachment (line 757, 891+)
- `input` — textarea with auto-resize (line 748-755)
- `msgs` — chat message container
- `setCore(state)` — updates core animation (idle/thinking/responding) (line 700-701)
- `addMsg(role, text, time, flag)` — appends a chat bubble

**Existing voice UI (added this session):**
- `micBtn` — microphone button in composer (line 760)
- `checkVoiceStatus()` — polls `/api/voice/status` every 1s, enables/disables mic based on sidecar readiness + `speaking` state (line 775-802)
- `startListening()` — calls `POST /api/voice/listen`, puts transcript in textarea, calls `send()` (line 804-831)
- CSS states: `.mic`, `.mic:disabled`, `.mic.listening` (red pulse animation) (line 85-89)

**Missing UI for Voice Mode:**
- No visual "listening" waveform or VAD indicator
- No barge-in/interrupt button during TTS playback
- No wake-word or continuous-listening toggle
- No voice settings panel (device, threshold, model) in UI
- No transcript review/edit before sending (auto-send on listen complete)

---

## 3. Frontend/Backend Communication

**Protocol:** HTTP REST over `ThreadingHTTPServer`, JSON request/body. No WebSocket for chat (WebSocket only used by whisper STT sidecar on port 8181).

**Key endpoints:**
| Endpoint | Method | Purpose | File:Line |
|---|---|---|---|
| `/api/chat` | POST | Send message, get reply; triggers `speech_output.speak(reply)` | `neon_server.py:466-489` |
| `/api/status` | GET | Full system status via `runtime.status()` | `neon_server.py:159-174` |
| `/api/model` | GET | Provider/model info | `neon_server.py:175-192` |
| `/api/voice/status` | GET | Voice sidecar readiness + speaking state | `neon_server.py:819-837` |
| `/api/voice/listen` | POST | Capture mic, return transcript | `neon_server.py:839-891` |
| `/api/vision/*` | GET/POST | Camera start/stop/preview/frame/analyze | `neon_server.py:731-815` |
| `/api/approvals` | GET/POST | Approval queue decisions | `neon_server.py:150-158, 449-464` |
| `/api/settings` | GET/POST | Provider keys, settings.toml edits | `neon_server.py:268-301, 501-560` |

**Server:** `ThreadingHTTPServer` — concurrent requests handled in separate threads. `_alan_lock` (`threading.RLock`) serializes all Alan-dependent operations.

---

## 4. Event Propagation

**Backend → Frontend:** Polling only. No WebSocket, no SSE, no push notifications from server to browser.
- `checkVoiceStatus()` polls `/api/voice/status` every 1000 ms.
- Camera preview polls `/api/vision/camera/frame` every 200 ms.
- Vision status polls every 2000 ms.

**Frontend → Backend:** `fetch()` calls on user action (send, mic click, attach, etc.).

**Internal event bus** (`core/events.py`): `EventBus` with `subscribe()`/`emit()`. Desktop subscribes to `task.finished`/`task.failed` for tray notifications (`window_neon.py:97-112`). Not exposed to frontend.

---

## 5. UI State Management

**Frontend state:** JavaScript variables in global scope (`micListening`, `micEnabled`, `attachedImages`, `imageAnalysis`, `analyzing`, `visionStreaming`, etc.). No state management library.

**Backend state:** `AlanNeonWindow` holds `self.alan`, `self.httpd`, `self.speech_output`, `self._tts_proc`, `self._voice_proc`. `NeonHandler` class attributes hold shared `alan`, `speech_output`, `voice_sidecar`.

**Turn ownership:** `Alan._turn_cond` (`assistant.py:134`) — reentrant Condition. Serializes all turns globally. A voice turn blocks a text turn and vice versa.

---

## 6. Audio Device Permissions

**Microphone access:** Handled entirely by the whisper sidecar process (PyAudio in `env\whisper\python`). The neon UI never directly accesses audio devices — it delegates to `/api/voice/listen` → `voice.listen()` → subprocess → PyAudio.

**No permission prompts:** Windows microphone access is granted at the OS level; Alan does not request or manage microphone permissions programmatically.

**No output device selection:** TTS plays through `winsound` default output device only (`voice.py:477`).

---

## 7. How Voice Mode Integrates Without Disruption

**Integration points (existing):**
- `speech_output = None` class attribute on `NeonHandler` — set by `AlanNeonWindow.init_alan()` (`window_neon.py:192-199`)
- `voice_sidecar = None` — set by `AlanNeonWindow`, used by `/api/voice/listen` to lazily start whisper sidecar (`neon_server.py:65`, `window_neon.py:198-199`)
- `POST /api/chat` already calls `NeonHandler.speech_output.speak(reply)` after each reply (`neon_server.py:482-488`)
- Mic button CSS and JS already added (`index.html` lines 85-89, 759-837)

**No disruption to existing functionality:**
- Text chat continues to work independently of voice
- Camera/vision endpoints unaffected
- Approval queue, settings, provider setup unaffected
- Turn ownership prevents concurrent voice/text execution

---

## 8. Gaps for Natural Conversational Voice

| Gap | Severity | Detail |
|---|---|---|
| No barge-in button | HIGH | User cannot interrupt TTS playback via UI; `SpeechOutput.stop()` exists but is not wired to a UI control |
| No continuous listening indicator | MEDIUM | No visual VAD/waveform; user cannot tell if Alan is "hearing" |
| No transcript pre-send review | MEDIUM | Transcript auto-sends; no edit/cancel before submission |
| No voice settings in UI | LOW | Device, threshold, model only editable in `settings.toml` |
| No WebSocket/SSE push | MEDIUM | Frontend must poll for voice status (1s interval) |
| Output device fixed | LOW | Cannot route TTS away from speakers feeding the mic |
