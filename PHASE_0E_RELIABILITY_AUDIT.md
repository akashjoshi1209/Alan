# PHASE_0E — CONCURRENCY AND RELIABILITY AUDIT (READ-ONLY AUDIT)

**Status:** Complete — verified against source code  
**Date:** 2026-11-20  
**Classification:** INFORMATIONAL  
**Restriction:** READ-ONLY. No source modified.

---

## 1. AsyncIO Usage

| Aspect | Finding | File:Line | Status |
|---|---|---|---|
| AsyncIO in main runtime | **None used.** All concurrency is threading-based. | Verified across codebase | Existing |
| AsyncIO in TTS servers | **None.** All three TTS servers use `http.server.ThreadingHTTPServer` (synchronous, threaded). | `tts_server_piper.py:337`, `tts_server.py:299`, `tts_server_qwen3.py:345` | Existing |
| AsyncIO in whisper sidecar | whisper-flow `fast_server.py` uses FastAPI (async endpoints) | `vendor\whisper-flow\whisperflow\fast_server.py` | Existing (sidecar only) |
| AsyncIO in neon server | **None.** `ThreadingHTTPServer` with synchronous handlers. | `neon_server.py:36, 878` | Existing |

**Implication:** Voice Mode must use threading, not asyncio, for integration with Alan's main process. The whisper sidecar is async (FastAPI) but communicates via HTTP/WebSocket — Alan's client side is synchronous (`urllib`, `websocket-client`).

---

## 2. Threading Architecture

| Component | Threading Model | File:Line | Status |
|---|---|---|---|
| Neon HTTP server | `ThreadingHTTPServer` — each request in a thread daemon | `neon_server.py:878` | Existing |
| Alan turn ownership | `threading.Condition` (`_turn_cond`) with owner thread ID tracking; reentrant | `assistant.py:134-144` | Existing |
| Alan streaming | Generation worker thread + bounded queue (maxsize=100) + watchdog timer | `assistant.py:613-740` | Existing |
| SpeechOutput dispatch | Single dispatch thread per `speak()` call; queue serializes multiple items | `speech_output.py:72-76` | Existing |
| Whisper recorder | Reader thread drains WebSocket; main thread captures mic + sends frames | `whisper_recorder.py:283-284` | Existing |
| Vision sampling | Background `_sampling_loop` daemon thread | `vision/engine.py:222-225` | Existing |
| Vision preview | Background preview capture thread | `tools/vision.py:292-294` | Existing |
| Scheduler | Background loop thread (`Scheduler`) | `core/scheduler.py` | Existing |
| TTS sidecar | Started as subprocess under Windows Job Object | `window_neon.py:201-266` | Existing |
| Voice sidecar | Started as subprocess under Windows Job Object | `window_neon.py:308-372` | Existing |

---

## 3. Event Loop Ownership

**No central event loop.** Each concurrency domain owns its threads:
- Neon UI: Qt main thread (PySide6 `QApplication.exec()`) + HTTP server threads
- Alan logic: Caller's thread (chat/CLI/HTTP handler) with turn ownership guard
- TTS: `SpeechOutput` dispatch thread per utterance
- Whisper: Recorder main thread + WebSocket reader thread

**Lock hierarchy** (documented in `assistant.py:603-604`):
```
_turn_cond (claimed during generation) -> _lock (held briefly during snapshot/finalization)
No lock held across yields.
```

**`_alan_lock`** (`neon_server.py:59`): `threading.RLock` protecting shared Alan runtime lifecycle across HTTP handler threads.

---

## 4. Cancellation Mechanisms

| Mechanism | Scope | File:Line | Status |
|---|---|---|---|
| `_turn_cancel` event | Stream cancellation; checked by generation worker before each queue put | `assistant.py:144, 726-732` | Existing |
| Watchdog timer | Reclaims abandoned stream after 3s deadline | `assistant.py:636, 733-738` | Existing |
| `SpeechOutput.stop()` | Clears queue, sets `_stop_evt`, joins dispatch thread (2s timeout) | `speech_output.py:83-92` | Existing |
| `whisper_recorder` stop | `stop` event + `flush`+`stop` protocol frames to sidecar | `whisper_recorder.py:271, 321-322` | Existing |
| `stream.close()` | Signals cancellation, waits for worker termination | `assistant.py:743+` | Existing |
| KeyboardInterrupt | `whisper_recorder.main()` catches, prints "aborted.", exits cleanly | `whisper_recorder.py:333-334` | Existing |

**Missing:** No cancellation of TTS playback mid-utterance (`winsound.PlaySound` is synchronous and cannot be interrupted). No VAD-triggered barge-in.

---

## 5. Concurrent Requests

| Scenario | Handling | Risk |
|---|---|---|
| Two chat turns simultaneously | `_turn_cond` serializes — second blocks until first completes | Low (degrades gracefully, no crash) |
| Voice listen + TTS playing | **No guard** — mic can open while TTS is playing (echo risk with speaker) | **HIGH** |
| HTTP chat + voice listen concurrently | Both share `_alan_lock`; listen blocks on chat if chat holds lock | Medium (latency, not corruption) |
| TTS queue + new speak | Priority-ordered queue; higher priority inserts at front | Low |
| Vision preview + analyze | Share single `CameraManager`; preview buffer avoids DirectShow contention | Low |

---

## 6. Error Handling

| Pattern | Detail | File:Line | Status |
|---|---|---|---|
| `say()` never raises | Returns `(bool, str)`; TTS failure costs only the sound | `voice.py:489` | Existing |
| Orchestrator `run()` never raises | Returns `AgentResult(success=False, error=...)` | `orchestrator.py:19-21` | Existing |
| `_chat_response` catches exceptions | Returns `{"reply": "[ERROR] ..."}` redacted | `neon_server.py:129-133` | Existing |
| `listen()` raises `RuntimeError` | On sidecar timeout, OSError, or non-zero exit | `voice.py:226-240` | Existing |
| Neon `/api/voice/listen` catches exceptions | Returns `{"ok": false, "error": ...}` | `neon_server.py:882-889` | Existing |
| Model failover | Router tries up to 3 providers, retries transient failures with backoff | `router.py:294-375` | Existing |
| Sidecar load failure | Recorded in `_LOAD_ERROR`, `/ready` reports it; server stays up | `tts_server_piper.py:168` | Existing |

---

## 7. Resource Cleanup

| Resource | Cleanup Mechanism | File:Line | Status |
|---|---|---|---|
| TTS sidecar | Windows Job Object (`KILL_ON_JOB_CLOSE`) + `terminate()`/`kill()` fallback | `window_neon.py:273-306` | Existing |
| Voice sidecar | Same Job Object pattern | `window_neon.py:374-399` | Existing |
| HTTP server | `shutdown()` + `server_close()` on `closeEvent` | `window_neon.py:411-419` | Existing |
| Mic stream | `stream.close()` + `audio.terminate()` in `finally` block | `whisper_recorder.py:342-350` | Existing |
| WebSocket | `ws.close()` in `finally`, reader thread `join(timeout=1.0)` | `whisper_recorder.py:342-348` | Existing |
| Alan runtime | `close()` stops scheduler, closes closeables in reverse, closes registry | `runtime.py:358-367` | Existing |
| Turn ownership | `_release_turn()` in `finally` blocks | `assistant.py:545-546` | Existing |

---

## 8. Race Conditions and Deadlocks

| Risk | Location | Severity | Mitigation Status |
|---|---|---|---|
| **Mic-open-during-TTS echo** | `neon_server.py:881` `_voice_listen()` called without checking `speech_output.is_playing()` | **CRITICAL** (with speaker) | **UNMITIGATED** |
| Two `start_voice_sidecar()` calls | Guarded by `self._voice_proc is not None` check | Low | Mitigated |
| HTTP handler holds `_alan_lock` during blocking `listen()` | `listen()` can block up to `max_seconds + 60` while holding lock | **HIGH** (serializes all Alan ops) | Lock released around `listen()` in current code |
| `SpeechOutput` dispatch thread + `stop()` race | `stop()` sets event then joins; dispatch checks event at loop top | Low | Mitigated |
| Turn ownership reentrancy | `_turn_cond` is reentrant; same-thread `ask()` during `stream()` works | Low | Mitigated |
| `whisper_recorder` reader thread + `stop` event | `stop.set()` causes blocked `recv()` to raise; thread exits | Low | Mitigated |
| Camera device contention | Single `CameraManager` singleton; preview buffer avoids DirectShow conflicts | Low | Mitigated |

**Critical race (unmitigated):** With a big speaker, TTS audio bleeds into the mic. `POST /api/voice/listen` opens the mic without checking if `SpeechOutput.is_playing()`. No echo cancellation, no VAD-based muting, no output device isolation.

---

## 9. Reliability Risks for Voice Mode

| Risk | Severity | Detail |
|---|---|---|
| Synchronous TTS playback cannot be interrupted | HIGH | `winsound.PlaySound` blocks until WAV finishes; user cannot barge-in |
| Mic open during TTS = feedback loop | CRITICAL | Speaker → mic → transcript → reply → TTS → speaker loop |
| Blocking `listen()` holds HTTP worker thread | MEDIUM | `ThreadingHTTPServer` worker blocked up to 60s+; other requests queue |
| No continuous listening | MEDIUM | Push-to-talk only; no wake-word or always-on VAD |
| Whisper model load latency | MEDIUM | First listen pays model load time (~1-2s for tiny.en) |
| No output device selection | LOW | TTS always plays default speaker; cannot isolate from mic |
| Sidecar crash mid-session | LOW | `listen()` raises RuntimeError; UI shows error; conversation survives |
