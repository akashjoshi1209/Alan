# PHASE_0B — AUDIO INFRASTRUCTURE AUDIT (READ-ONLY AUDIT)

**Status:** Complete — verified against source code  
**Date:** 2026-11-20  
**Classification:** INFORMATIONAL  
**Restriction:** READ-ONLY. No source modified.

---

## 1. Whisper-Flow STT Integration (SPEECH-IN)

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Sidecar | `whisperflow.fast_server:app` on `127.0.0.1:8181` | `vendor\whisper-flow\whisperflow\fast_server.py:141` | Existing |
| Endpoints | `GET /ready`, `GET /health`, `POST /transcribe_pcm_chunk`, `WebSocket /ws` | `fast_server.py:59,65,78,141` | Existing |
| `/ready` response | `{protocol_version, models, model_loaded}` | `fast_server.py:71-73` | Existing |
| Client protocol | Binary: 16 kHz mono int16 PCM. Text: JSON control (`start`/`flush`/`stop`). Results: `{"is_partial": bool, "data": {"text": ...}, "time": ms}` | `whisper_recorder.py:10-13` | Existing |
| Client entry | `whisper_recorder.py:main()` — checks `/ready`, opens mic, streams over WebSocket, silence-detects, finalizes with `flush`+`stop`. | `whisper_recorder.py:237-379` | Existing |
| Sidecar interpreter | `env\whisper\python\python.exe` | `voice.py:59` | Existing |
| Vendor source | `vendor\whisper-flow\` (git-ignored) | `voice.py:57` | Existing |
| Models on disk | `tiny.en.pt` (75 MB), `small.pt` (460 MB) under `vendor\whisper-flow\whisperflow\models\` | Verified on disk | Existing |
| Default model | `tiny.en.pt` | `config.py:459`, `settings.toml:326` | Existing |
| Sample rate | 16000 Hz | `whisper_recorder.py:41` | Existing |
| Frame size | 1024 samples (64 ms at 16 kHz) | `whisper_recorder.py:42` | Existing |
| Audio format | int16 mono | `whisper_recorder.py:200-206` | Existing |
| Silence detection | `SilenceDetector`: threshold-based, speech-seen gating, `silence_ms` quiet stop, `max_seconds` backstop. | `whisper_recorder.py:100-137` | Existing |
| Peak detection | `peak()` — largest abs int16 sample per frame, uses `array` module (no numpy). | `whisper_recorder.py:85-97` | Existing |
| Transcript assembly | `final_texts()` — finals only (partials replace each other, never appended). | `whisper_recorder.py:140-154` | Existing |
| Exit codes | 0=OK, 2=sidecar unreachable/wrong protocol, 3=no microphone | `whisper_recorder.py:45-47` | Existing |
| Device selection | `--device` PyAudio index, -1 = Windows default | `whisper_recorder.py:70`, `voice.py:180` | Existing |
| Sidecar start script | `scripts\whisper-serve.ps1` — **MISSING** (referenced in `voice.py:656` but file does not exist) | Verified absent | **MISSING** |

**Device measurement (performed this session):** PyAudio indices 1/8/18/29 all report "Microphone (USB PnP Sound Device)" or "Microphone (Iriun Webcam)" under different host APIs. Index 8 at 44100 Hz mono showed strong signal (peak 32761). Index 1 (same name, different host API) was silent (peak 9). **Index 8 is the verified working mic.**

---

## 2. TTS Integration (SPEECH-OUT)

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Piper TTS server | `tts_server_piper.py` on `127.0.0.1:8182`, RTF ~0.2 (faster than real time on CPU) | `tts_server_piper.py` | Existing |
| OmniVoice TTS server | `tts_server.py` on 8182, 613M diffusion, RTF ~356 on CPU — unusable here | `tts_server.py` | Existing (not default) |
| Qwen3-TTS server | `tts_server_qwen3.py` on 8182, 0.6B/1.7B LLM-based, voice design support, opt-in | `tts_server_qwen3.py` | Existing (opt-in) |
| All TTS endpoints | `GET /ready`, `POST /synthesize` → `audio/wav` | All three servers | Existing |
| `/ready` response | `{status, protocol_version, model, device, model_loaded, load_error, dtype, max_chars}` | `tts_server_piper.py:259-268` | Existing |
| Voice name | `en_US-ryan-medium` (default), configurable via `TTS_VOICE` | `tts_server_piper.py:92` | Existing |
| Sample rate | Piper: 22050 Hz; Qwen3-TTS: 24000 Hz | `tts_server_piper.py:122`, `tts_server_qwen3.py:109` | Existing |
| MAX_CHARS | 1200 per utterance (all three servers agree) | `tts_server_piper.py:106`, `voice.py:336` | Existing |
| `SpeechOutput` class | Queue + priority + interrupt + engine selection + health check. Delegates to `voice.say()`. | `speech_output.py:35` | Existing |
| `SpeechOutput.speak()` | Enqueues text, starts dispatch thread if idle, priority ordering | `speech_output.py:51-81` | Existing |
| `SpeechOutput.stop()` | Clears queue, sets stop event, joins thread (2s timeout) | `speech_output.py:83-92` | Existing |
| `SpeechOutput.is_playing()` | Returns `_in_progress or bool(queue)` | `speech_output.py:94-97` | Existing |
| `voice.say()` | Strips markdown, splits into ≤1200-char chunks, synthesizes + plays sequentially via winsound (synchronous) | `voice.py:482-575` | Existing |
| `voice.for_speech()` | Markdown stripping rules for speakable text | `voice.py:296-329` | Existing |
| TTS sidecar start script | `scripts\tts-serve.ps1` — **EXISTS** (referenced in `window_neon.py:202`) | Verified present | Existing |
| TTS auto-start | `window_neon.py:_start_tts_sidecar()` called at desktop launch | `window_neon.py:71` | Existing |
| Voice sidecar auto-start | **NOT at startup** — `start_voice_sidecar()` exists but is only called lazily from neon_server `/api/voice/listen` | `window_neon.py:308` | Partially implemented |

---

## 3. Microphone Capture

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Library | PyAudio (late import in sidecar interpreter only) | `whisper_recorder.py:193` | Existing |
| Stream config | `paInt16`, 1 channel, 16000 Hz, `frames_per_buffer=1024` | `whisper_recorder.py:200-206` | Existing |
| Device open | `_open_stream(device)` — uses `input_device_index` if >= 0, else Windows default | `whisper_recorder.py:190-211` | Existing |
| Default device behavior | `audio.get_default_input_device_info()["index"]` when device=-1 | `whisper_recorder.py:198` | Existing |
| Documented problem | Windows default input device is frequently a silent jack; settings.toml comment notes measured peak of 54 vs threshold 500 | `config.py:479-482` | Existing (documented) |
| Device pinning | `voice.device` setting floors at -1, passed to recorder | `config.py:929`, `whisper_recorder.py:263` | Existing |

---

## 4. Audio Playback

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Playback library | `winsound` (Windows-only, lazy import) | `voice.py:463` | Existing |
| Playback mode | Synchronous (`SND_FILENAME`) — caller waits until sentence finishes | `voice.py:477` | Existing |
| Scratch file | `tempfile.NamedTemporaryFile(suffix=".wav")`, deleted after play | `voice.py:466-479` | Existing |
| No output device selection | Plays through default output device only; no way to route to specific speaker | `voice.py:456-479` | Existing |

---

## 5. Audio Buffering

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Whisper streaming | Raw PCM frames sent over WebSocket as captured; no client-side buffering beyond one frame | `whisper_recorder.py:296-299` | Existing |
| Reader thread | `_reader()` drains WebSocket on a daemon thread so microphone capture never blocks on socket recv | `whisper_recorder.py:214-234` | Existing |
| TTS generation | Piper `_GEN_LOCK` serializes concurrent synthesis; Qwen3-TTS `_GEN_LOCK` same | `tts_server_piper.py:118`, `tts_server_qwen3.py:106` | Existing |
| Speech queue | `SpeechOutput._queue` with priority ordering, single dispatch thread | `speech_output.py:46-49` | Existing |
| Stream queue (LLM) | Bounded queue maxsize=100 with backpressure; worker blocks on put, checks cancel | `assistant.py:62, 626-637` | Existing |

---

## 6. Speech Detection (VAD)

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Method | Amplitude threshold (peak int16 per 64 ms frame) — not ML-based VAD | `whisper_recorder.py:85-97`, `100-137` | Existing |
| Threshold | `voice.threshold` (default 500, clamped 1-32767) | `config.py:925`, `whisper_recorder.py:69` | Existing |
| Speech-seen gating | Silence timer only starts after first frame above threshold (prevents quiet room from ending turn prematurely) | `whisper_recorder.py:125-132` | Existing |
| Turn end | `silence_ms` quiet after speech, or `max_seconds` hard stop | `whisper_recorder.py:130-132` | Existing |
| Loudest-frame reporting | `peak_seen` reported when no speech detected, to distinguish muted mic from quiet room | `whisper_recorder.py:361-378` | Existing |
| No noise suppression | No spectral subtraction, no AEC, no beamforming | Verified absent | **MISSING** |

---

## 7. Playback Cancellation / Interrupt

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| `SpeechOutput.stop()` | Clears queue, sets `_stop_evt`, joins dispatch thread | `speech_output.py:83-92` | Existing |
| Interrupt priority | Higher-priority `speak()` inserts at front of queue; next dispatch iteration picks it up | `speech_output.py:62-70` | Existing |
| No mid-utterance cut | `winsound.PlaySound` is synchronous — cannot interrupt a playing WAV mid-stream | `voice.py:477` | Existing (limitation) |
| Echo guard | **NOT IMPLEMENTED** — no mechanism to disable mic while TTS is playing; no `is_playing()` check before opening mic in the neon UI listen path | Verified absent | **MISSING** |

---

## 8. Audio Device Management

| Aspect | Detail | File:Line | Status |
|---|---|---|---|
| Device enumeration | PyAudio `get_device_count()` / `get_device_info_by_index()` | `whisper_recorder.py:197` | Existing |
| No output device enumeration | Only input device configurable; output always default | `voice.py:456-479` | Existing |
| No device persistence beyond settings | `voice.device` is the only persisted choice | `config.py:483`, `settings.toml:343` | Existing |
| No Windows audio session isolation | Shares default audio stack with all apps | Verified absent | Existing |

---

## 9. Formats & Sample Rates Summary

| Component | Format | Sample Rate | Channels |
|---|---|---|---|
| Whisper input | int16 PCM | 16000 Hz | 1 (mono) |
| Piper TTS output | WAV (int16) | 22050 Hz | 1 (mono) |
| Qwen3-TTS output | WAV (int16) | 24000 Hz | 1 (mono) |
| OmniVoice TTS output | WAV (via soundfile) | model-dependent (~24000) | 1 (mono) |
| winsound playback | WAV file | system default | system default |
| Windows mic (index 8) | int16 | 44100 Hz | 1 (mono) — resampled by PyAudio to 16000 |

---

## 10. Reusability for Voice Mode

**Reusable (existing):**
- Whisper STT client + sidecar protocol (`voice.py`, `whisper_recorder.py`)
- TTS servers + `SpeechOutput` queue/interrupt (`speech_output.py`, `tts_server_piper.py`)
- Microphone capture with device pinning (`whisper_recorder.py:_open_stream`)
- Silence detection / turn-end (`whisper_recorder.py:SilenceDetector`)
- Turn ownership (`assistant.py:_turn_cond`) — prevents concurrent voice/text turns
- Permission gate — voice input requires no new capabilities (transcript is plain text)

**Missing / partially implemented:**
- **`scripts\whisper-serve.ps1`** — launcher script missing (sidecar cannot auto-start)
- **Echo cancellation / AEC** — none; big-speaker bleed is an unmitigated risk
- **Mic-during-TTS guard** — no `is_playing()` check before opening mic
- **Output device selection** — cannot route TTS away from the mic's speaker
- **Continuous/VAD listening** — push-to-talk only; no always-on listening
- **Streaming TTS** — all synthesis is synchronous, non-streaming WAV
- **Voice activity detection (ML)** — amplitude threshold only, no webrtcvad/silero
