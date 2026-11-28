# Alan TTS/STT Flaw Audit

- **Date:** 2026-11-28
- **Repository:** `C:\work\Alan`
- **Scope:** Alan's live text-to-speech (TTS), speech-to-text (STT/Whisper), audio I/O sidecar, and shared desktop/CLI integration paths.
- **Mode:** The audit itself was read-only; no source code was changed during the audit, and this report was the only file created by the audit.
- **Secrets:** No `.env` file, API key, token, password, or credential value was opened, printed, or reproduced here.
- **Codegraph:** Not available for this repository (no `.codegraph/` directory), so direct `read`, `grep`, and `glob` tools were used.

---

## 1. Executive summary

Alan's voice stack has **37 concrete findings**: **2 critical**, **8 high**, **21 medium**, and **6 low**. The dominant problem is not model quality — both sidecars can start and answer correctly — but **lifecycle and contract drift**: components report success without proving that audio actually reached a device, reservations are logical only, several advertised capabilities were never implemented, and documentation describes a different product than the launcher ships.

The two critical defects are the most user-visible:

1. **Neon desktop TTS synthesizes a WAV but never opens the audio-sidecar playback session.** PCM is queued into `AudioEngine`, but the WebSocket that forwards it to the speaker is never connected because `AudioEngine.reserve_tts()` is never called. The user hears nothing while logs say `said N bytes`.
2. **CLI TTS passes no audio engine at all.** `_play()` returns immediately when `engine is None`, yet `say()` still returns `True`. `alan ask` and `/voicemode` can complete silently with a success note.

The same false-success pattern appears in STT: the engine transport drains final transcripts into a local list and throws them away, and the recorder waits a fixed 5 seconds for finals even though the documented `small.pt` model needs about 12.8 seconds for 4 seconds of speech.

Security-relevant issues are limited but real: `tts-serve.ps1:25-26` kills whatever process owns port 8182 without checking identity; a configured STT API key is passed on the recorder command line; and the engine STT path builds an `X-Api-Key` header that its WebSocket client cannot send.

---

## 2. Runtime snapshot observed during the audit

### Processes

| Process | PID | Command (sanitized) | Role |
|---|---:|---|---|
| `python.exe` | 5792 | `"C:\work\Alan\env\whisper\python\python.exe" -m uvicorn whisperflow.fast_server:app --host 127.0.0.1 --port 8181` | Whisper/STT sidecar |
| `python.exe` | 10152 | `C:\work\Alan\env\audio\python\python.exe C:\work\Alan\src\audio_sidecar.py` | Audio I/O sidecar |
| `python.exe` | 23980, 5360 | `chroma-mcp.exe … --data-dir C:/Users/joshi/.claude-mem/chroma` | Unrelated claude-mem MCP processes |
| `ollama.exe` | 17436 | `ollama.exe serve` | Unrelated local model server |
| `ollama app.exe` | 22088 | `ollama app.exe` | Unrelated local model server |

No Alan desktop process was running at snapshot time.

### Listening ports

| Port | Owner PID | State |
|---:|---:|---|
| 8181 | 5792 | Whisper HTTP/WS sidecar listening |
| 8183 | 10152 | Audio I/O sidecar listening |
| 8182 | — | **No listener**; Piper/TTS sidecar stopped |

### Endpoint probes

```
http://127.0.0.1:8181/ready  -> HTTP 200 {"status":"ok","version":"1.3.0","protocol_version":1,"models":["small.pt","tiny.en.pt"],"model_loaded":true,"active_sessions":0}
http://127.0.0.1:8181/health -> HTTP 200 "Whisper Flow V1.3.0"
http://127.0.0.1:8181/status -> HTTP 404
http://127.0.0.1:8182/ready  -> timed out (no listener)
http://127.0.0.1:8182/health -> timed out (no listener)
http://127.0.0.1:8182/status -> timed out (no listener)
http://127.0.0.1:8183/ready  -> HTTP 426 Upgrade Required
http://127.0.0.1:8183/health -> HTTP 426 Upgrade Required
http://127.0.0.1:8183/status -> HTTP 426 Upgrade Required
```

The 8183 responses are expected: that service is WebSocket-only.

### Launcher lifecycle evidence

From `data\logs\alan-launcher.log`:

```
2026-11-28 13:53:40 [INFO] port plan: audio=verified Alan service; piper=port free
2026-11-28 13:53:40 [INFO] reusing audio pid=10152
2026-11-28 13:53:44 [INFO] piper ready pid=19872
2026-11-28 14:12:06 [INFO] alan desktop exited code=0
2026-11-28 14:12:10 [INFO] stopped piper pid=19872
2026-11-28 14:12:11 [INFO] port 8183 not owned by this launcher after cleanup
2026-11-28 14:12:11 [INFO] port 8182 has no listener after cleanup
2026-11-28 14:56:28 [INFO] reusing audio pid=10152
2026-11-28 14:56:31 [INFO] piper ready pid=23520
2026-11-28 14:58:11 [INFO] alan desktop exited code=0
2026-11-28 14:58:15 [INFO] stopped piper pid=23520
2026-11-28 14:58:16 [INFO] port 8183 not owned by this launcher after cleanup
2026-11-28 14:58:17 [INFO] port 8182 has no listener after cleanup
```

Interpretation: Whisper (8181) and Audio I/O (8183) survive desktop shutdown; the TTS sidecar (8182) is stopped on every desktop exit. This asymmetry means the UI can report a partially ready voice stack.

Piper logs `data\logs\alan-launcher-piper-20261128-145628.err.log` and `...135340.err.log` show normal startup and `POST /synthesize HTTP/1.1 200`, so the backend itself is capable of synthesis when started. The failures below are in the client/wiring layer.

---

## 3. Findings

Severity reflects user impact and likelihood on this machine. “Latent” means the defect is structurally present but not currently triggered by the checked configuration.

### CRITICAL

#### C1. Desktop TTS synthesizes audio but never opens a playback session — replies are silent

- **Evidence:** `src/alan/speech_output.py:169-187` reserves only `AudioCoordinator.reserve_tts()`. A grep across `src` finds `AudioEngine.reserve_tts()` defined at `src/alan/audio_engine.py:751` but never called. `audio_engine.py:751-784` is the code that sends `playback.start` to the sidecar. `audio_engine.py:957-964` forwards PCM to the sidecar only when `self._ws is not None and self._ws.is_connected()`. The sidecar accepts playback PCM only from the client that owns an active playback session (`src/audio_sidecar.py:700-716`, `760-773`). Neon capture uses the recorder subprocess, not the engine (`src/alan/desktop/neon_server.py:2093-2096`, `src/alan/voice.py:421-441`), so nothing else opens the engine connection.
- **Assumption not enforced:** A logical `AudioCoordinator` token implies a physical sidecar playback session. It does not; `audio_coordinator.py:9-14` explicitly says it never opens devices.
- **Scenario / reproduction:** With Neon open, TTS enabled, and the Piper sidecar healthy, send a chat message. `speech_output.speak()` runs `_say()`; WAV is synthesized; `_play()` queues PCM into `_output_buffer`; no `playback.start` was sent, so no binary frame reaches the speaker. Logs report `said N bytes`; the room stays silent.
- **Impact:** Core advertised feature is non-functional on the primary desktop surface, with misleading success telemetry.
- **Fix:** In `SpeechOutput._dispatch_loop()`, call `self._engine.reserve_tts(...)` around `_say()` and release it in `finally`, or make `_play()` establish a playback session before submitting frames. Add an end-to-end test asserting `playback.start` is sent and PCM is accepted by a fake sidecar.

#### C2. CLI TTS is a silent no-op but reports success

- **Evidence:** `src/alan/cli.py:818` calls `voice_mod.say(settings.voice, reply)` with no `engine`. `src/alan/voice.py:1042-1061` returns immediately when `engine is None`. `voice.py:904-913` returns `True, "said … bytes"`. Live config has `tts_enabled = true` and `tts_play = true` (`config/settings.toml:373-374`). `cli.py:819-820` suppresses the note on typed asks when `spoken` is true.
- **Assumption not enforced:** `_play()` still has a local `winsound.PlaySound` fallback after the sidecar refactor. It does not.
- **Scenario / reproduction:** Run `alan ask "hello"` or use `/voicemode`. Synthesis latency is paid, a success note is printed in voice mode, and no sound is produced.
- **Impact:** Same false-success contract as C1 on the CLI surface; voice mode's `announce=True` ambiguity is exactly what users rely on to know a turn completed.
- **Fix:** Create/start an `AudioEngine` in `_speak()`, reserve/release TTS, and pass it to `say()`. Alternatively restore a real local player and return `spoken=False` when no output path exists.

---

### HIGH

#### H1. Engine STT path discards every final transcript

- **Evidence:** `src/alan/voice.py:654-664` drains `results` into `pending` and then does `pass`; `voice.py:673` joins the now-empty `results`. `voice.py:556-559` declares `finals` and `transcript_lock` but never uses them. Finals are appended to `results` at `voice.py:579-580`.
- **Assumption not enforced:** Finals accumulate and are joined after the drain.
- **Scenario / reproduction:** Use the CLI or Qt desktop engine path (`listen_via_engine`). Whisper returns a correct final transcript; flush/stop succeed; the returned string is empty.
- **Impact:** All engine-path STT users lose every utterance. The NEON mic button uses the recorder subprocess path and is unaffected.
- **Fix:** Accumulate `finals.extend(pending)` under the lock and join `finals`; remove or actually use the dead `transcript_lock`/`finals` declarations.

#### H2. Fixed 5-second final drain truncates slower STT models

- **Evidence:** `src/whisper_recorder.py:495-507` waits `deadline = time.monotonic() + 5.0` after `flush`/`stop`, with no end-of-stream marker. `docs/integrations/whisper.md:70-79` records `small.pt` taking about 12.8 seconds to transcribe 4 seconds of speech on this host.
- **Assumption not enforced:** The sidecar always finalizes within 5 seconds.
- **Scenario / reproduction:** Set `[voice] model = "small.pt"`, speak a short sentence, and stop. The recorder exits after 5 seconds with an empty or partial final even though the server is still working.
- **Impact:** Silent transcript loss; NEON reports a successful empty capture.
- **Fix:** Wait for an explicit server `done`/`end` message with a configurable, model-aware timeout, or drain until the socket closes. Never infer completion from a fixed short timer.

#### H3. Capture buffer is mutated under two different locks; duration accounting drifts

- **Evidence:** `src/alan/audio_engine.py:1081-1110` appends/evicts under `_capture_buffer_lock` and maintains `_capture_buffer_total_seconds`. `audio_engine.py:1157-1170` pops from the same deque under `_capture_condition` only and does not decrement the total. Reset at `1172-1175` happens under the other lock.
- **Assumption not enforced:** All deque mutations are serialized by one lock.
- **Scenario / reproduction:** Under active capture, the consumer thread pops frames while the producer thread appends/evicts. The accounting monotonically overstates buffer duration, so the eviction loop at `1096-1106` drops far more frames than intended.
- **Impact:** Audible audio loss into STT, wrong `buffer_duration_seconds()` diagnostics, and a real race on `deque`.
- **Fix:** Use one lock for every deque mutation, decrement the total in `get_mic_capture_frame()`, and wait on the condition while holding that lock.

#### H4. `SpeechOutput.stop()` cannot interrupt playback and leaves stale queue/worker state

- **Evidence:** `src/alan/speech_output.py:92-101` clears the queue, sets the stop event, clears `_in_progress`, and joins only 2 seconds. `speech_output.py:175-181` can reinsert an item after stop was requested. `speech_output.py:183-184` runs synchronous `_say()` with no cancellation token. `voice.py:933` uses a 300-second `urlopen` timeout; `voice.py:1185-1191` plays chunks synchronously.
- **Assumption not enforced:** `_say()` observes `_stop_evt` or is otherwise interruptible.
- **Scenario / reproduction:** Press Stop during a long synthesis. `join(2.0)` times out and `stop()` returns, but the old worker keeps playing; a new `speak()` clears the event and starts a second worker. `is_playing()` can also return true because a reinserted queue entry exists with no live dispatch thread.
- **Impact:** Barge-in fails, audio overlaps, and NEON can return HTTP 409 “Alan is speaking” even when no worker is alive.
- **Fix:** Use a generation/cancellation token threaded into synthesis and playback, let the worker exclusively clear `_in_progress`, block/abort before allowing a new dispatch, and derive `is_playing()` from a live thread rather than queue contents.

#### H5. STT API-key header is built but structurally cannot be sent on the engine path

- **Evidence:** `src/alan/voice.py:553-554` builds `header = [f"X-Api-Key: ..."]`; `voice.py:585-590` constructs `WebSocketClient(...)` without it. `src/alan/audio_ws_client.py:62-70` has no `headers` parameter; `audio_ws_client.py:109-117` hardcodes handshake headers. The recorder path does send it (`voice.py:222-223` → `whisper_recorder.py:70`, `429-434`).
- **Assumption not enforced:** The `header` variable authenticates the WebSocket.
- **Scenario / reproduction:** Configure a non-empty `[voice] api_key` against a sidecar that requires it. Recorder-path mic works; engine-path mic fails the handshake and returns no transcript.
- **Impact:** Path-dependent authentication failure with no diagnostic. Latent on this machine because `api_key = ""` (`config/settings.toml:362`).
- **Fix:** Add a `headers` argument to `WebSocketClient` and inject it into the handshake, or delete the dead variable and document that the engine path is unauthenticated.

#### H6. Neon echo-prevention guards fail open when `is_playing()` raises

- **Evidence:** `src/alan/desktop/neon_server.py:2001-2006` and `2068-2073` set `speaking = False` in `except` despite the comment “fail closed: treat unknown as not speaking”. The same pattern is at `902-907` for `/api/voice/test-device`. The UI disables the mic only when `speaking === true` (`resources/neon/index.html:984-1004`).
- **Assumption not enforced:** Unknown speaking state is safe to treat as “not speaking.” For echo prevention the safe default is the opposite.
- **Scenario / reproduction:** A transient exception in `is_playing()` while Alan is talking makes `/api/voice/listen` return 200 and open the recorder, capturing Alan's own speech into the transcript.
- **Impact:** Self-echo feedback loop and corrupted user turns.
- **Fix:** Treat the exception as `speaking = True`, return HTTP 409 with a redacted diagnostic, and add tests for all three exception paths.

#### H7. Cross-process audio lock is an always-true shim and Neon capture bypasses the sidecar that would arbitrate

- **Evidence:** `src/alan/audio_engine.py:830-842` always sets and returns `True`; Neon calls it at `neon_server.py:2016-2027` before capturing via the recorder subprocess at `2093-2096`. `voice.py:421-441` starts that subprocess, which owns the physical mic directly. `cli.py:1012-1015` already notes cross-process mic sharing is unsupported.
- **Assumption not enforced:** The sidecar singleton enforces single ownership for all capture paths. It only arbitrates engine-owned sessions.
- **Scenario / reproduction:** Start `alan /voicemode` in one terminal and press the Neon mic button. Both acquire the “lock”; both open the same microphone; one gets `DeviceBusy` or garbled audio while the UI reports normal capture.
- **Impact:** No real cross-process exclusion for the most common capture path.
- **Fix:** Implement a real interprocess file lock with heartbeat/PID ownership covering the recorder path, or route Neon capture through `AudioEngine.reserve_mic()` and remove subprocess mic ownership. Update comments and tests.

#### H8. Audio reservations report success when the sidecar is unreachable

- **Evidence:** `src/alan/audio_engine.py:677-728` (`reserve_mic`) and `751-801` (`reserve_tts`) return `True` when `_send_control` replies `None` (`716-720`, `789-793`). `_voice_status_payload()` at `neon_server.py:835-874` checks only Whisper `/ready` via `voice.ready`; it never probes 8183.
- **Assumption not enforced:** Logical ownership is sufficient even without a physical device owner.
- **Scenario / reproduction:** Stop the audio sidecar (port 8183) while leaving Whisper (8181) up. Mic/TTS reserve “successfully”; no sound or capture reaches the sidecar; `/api/voice/status` still reports voice ready.
- **Impact:** Silent degradation presented as healthy.
- **Fix:** Fail reservations when the sidecar is required, or return a degraded status and disable mic/speaker controls. Include an 8183 handshake result in `/api/voice/status`.

---

### MEDIUM

#### M1. Priority does not interrupt the item currently playing

- **Evidence:** `src/alan/speech_output.py:63-64` claims higher priority interrupts lower-priority items in progress. `71-79` only reorders the pending list; `150-197` plays the popped item to completion.
- **Scenario / reproduction:** Enqueue a high-priority reply while a long answer is speaking; it waits for the current answer to finish, and `is_playing()` keeps the mic blocked.
- **Fix:** Implement real preemption with cancellation, or change the docstring/API to say “priority orders pending items only.”

#### M2. `health_check()` is broken and has no callers

- **Evidence:** `speech_output.py:108-131` calls `_say(temp_settings, "", tts_play=False)` at line 124. Real `voice.say()` (`voice.py:1114-1121`) has no `tts_play` parameter and returns `False, "nothing to say"` for empty text (`1143-1145`). Grep found no production caller; `tests/test_speech_output.py:45` uses a fake `_say` that accepts `tts_play`, hiding the mismatch.
- **Scenario / reproduction:** Call `SpeechOutput.health_check()`; it raises `TypeError`. After removing the kwarg it would still always report unhealthy without contacting the sidecar.
- **Fix:** Remove the kwarg, probe `/ready` directly or synthesize a short non-empty string with `tts_play=False`, and add a test using the real signature. Expose the result in `/api/voice/status`.

#### M3. Engine selection and fallback are advertised but not implemented

- **Evidence:** `speech_output.py:1-11` promises engine selection and fallback; `29-34` defines `Engine.PIPER`, `OMNIVOICE`, `QWEN3TTS`, `DISABLED`; `183-184` always delegates to the single configured `voice.say()` path.
- **Scenario / reproduction:** Set `Engine.QWEN3TTS`; nothing changes. A failed synthesis produces only a dim note (`voice.py:886-891`); no fallback occurs.
- **Fix:** Implement selection/fallback or remove the claims and constants until implemented.

#### M4. Partial chunk failures are reported as success

- **Evidence:** `voice.py:1205-1215` returns `True` when at least one chunk succeeds; `cli.py:819-820` suppresses the note when `spoken` is true and `announce` is false; `tests/test_tts.py:682-699` codifies this.
- **Scenario / reproduction:** A long reply splits into chunks; one chunk fails synthesis, the rest play. CLI reports success silently.
- **Fix:** Return a structured status such as `{complete: false, chunks_failed: 1}` and make the CLI surface partial failure.

#### M5. Playback submission failures are swallowed and still counted as spoken

- **Evidence:** `voice.py:1108-1111` logs and returns from `_play()` on any exception. `voice.py:904-913` only catches exceptions raised by `player`, which `_play()` does not raise.
- **Scenario / reproduction:** Malformed WAV or a resampling error causes a warning and return; `say()` still returns `True, "said … bytes"`.
- **Fix:** Make `_play()` return a success flag or raise a typed failure that `_say_one_chunk()` converts to `(False, note)`.

#### M6. TTS readiness uses the microphone timeout setting

- **Evidence:** `voice.py:735` uses `settings.timeout` for TTS `/ready`; `src/alan/config.py:659-660` defines that as mic readiness timeout, while `config.py:680-685` defines `tts_timeout = 300.0` used for synthesis at `voice.py:933`. Live values are `timeout = 3.0` and `tts_timeout = 300.0` (`config/settings.toml:356,376`).
- **Scenario / reproduction:** A cold sidecar taking more than 3 seconds to answer `/ready` is reported down by doctor/status even though synthesis would wait 300 seconds.
- **Fix:** Use `settings.tts_timeout` in `tts_ready()` or add an explicit `tts_ready_timeout`.

#### M7. `TTS_MAX_SECONDS` is defined but never enforced or reported; requests cannot be cancelled

- **Evidence:** `src/tts_server.py:82-83`, `src/tts_server_piper.py:70,109`, and `src/tts_server_qwen3.py:46-47,99` define/describe a bound. Generation runs under a global lock (`tts_server.py:169-172`, `tts_server_piper.py:203-220`, `tts_server_qwen3.py:195-229`). `/ready` payloads include only `max_chars` (`tts_server.py:219-228`, piper `259-268`, qwen3 `264-273`). No code checks the deadline during generation.
- **Scenario / reproduction:** A client times out at `tts_timeout` while the sidecar keeps generating inside `_GEN_LOCK`; every later TTS request blocks with no cancellation mechanism.
- **Fix:** Enforce a deadline inside generation with cooperative cancellation, add `max_seconds` to `/ready`, or document the constant as advisory only.

#### M8. TTS launcher kills any process owning port 8182

- **Evidence:** `scripts/tts-serve.ps1:25-26` calls `Stop-Process` on `Get-NetTCPConnection -LocalPort $Port .OwningProcess` with no identity check.
- **Scenario / reproduction:** An unrelated service listens on 8182; running `tts-serve.ps1` force-kills it.
- **Impact:** Local destructive behavior outside Alan's own process tree.
- **Fix:** Verify process path/command line, use a launcher-owned PID file, or refuse to start when the port owner is unknown.

#### M9. Desktop reports “sidecar started” before readiness and discards errors

- **Evidence:** `src/alan/desktop/window.py:188-196` and `window_neon.py:295-313` redirect launcher stdout/stderr to `DEVNULL` and print success immediately after `Popen`. Real errors go to `scripts/tts-serve.ps1:15-22,67-82`.
- **Scenario / reproduction:** Missing interpreter, missing voice, or failed port bind leaves the GUI claiming the sidecar started with no diagnostic.
- **Fix:** Capture launcher output under `data\logs\tts\`, poll `/ready` before reporting success, and surface a degraded status.

#### M10. STT Cancel cannot override a prior Stop, and a dead reader thread does not stop capture

- **Evidence:** `src/whisper_recorder.py:455-458` reads the control file only when `requested_mode` is empty, making `stop` sticky; cancel is only detected on the next loop iteration. `469-471` checks stop/VAD and then sends the already-read frame. The reader sets `stop` on socket death at `334-353`, but the main loop never checks that event until the drain at `503`.
- **Scenario / reproduction:** Press mic, then Cancel; one more captured frame can still reach Whisper. If the socket dies mid-utterance, capture continues until VAD or `max_seconds` (60 s configured).
- **Fix:** Poll the control file unconditionally every iteration, give cancel precedence, re-check after `stream.read()` before `ws.send()`, and check `stop.is_set()` at the top of the main loop.

#### M11. `heard_nothing` gate can discard quiet speech and admit noise

- **Evidence:** `src/whisper_recorder.py:539-545` blanks the transcript when `level_speech_frames == 0`; `465-466` counts any frame with `peak >= threshold`. `config/settings.toml:368` sets `threshold = 500`; `docs/integrations/whisper.md:139` records idle noise at peak 2488 on this machine.
- **Scenario / reproduction:** A quiet speaker's finals are discarded entirely; in a noisy room every frame counts as speech, so noise-generated finals reach chat.
- **Fix:** Use `detector.speech_seen` plus RMS/DC/clipped metrics already collected at `460-468`, and require sustained speech rather than a single peak.

#### M12. Engine STT ignores `prompt`, `no_speech_seconds`, and frame-format metadata

- **Evidence:** `src/alan/voice.py:599-607` sends only `type`, `model`, and optional `language`. The recorder path sends `--prompt` (`voice.py:220-221`) and `--no-speech-seconds` (`whisper_recorder.py:73,449`). `voice.py:610-643` computes `frame_ms` from engine settings and forwards `frame.data` raw without validating `sample_rate`, `channels`, or `sample_width`.
- **Scenario / reproduction:** A configured vocabulary hint is silently ignored on CLI/desktop; a silent room records for the full 60 seconds; a stereo/48 kHz frame yields wrong VAD timing and a protocol mismatch.
- **Fix:** Include `prompt` in the engine start frame, add a no-speech deadline, and validate/convert frame format at the boundary with a loud failure on mismatch.

#### M13. AEC playback timeline timestamps are fabricated rather than observed

- **Evidence:** `src/alan/voice.py:1084-1107` submits output/reference frames using `time.monotonic()` at submission time. `voice.py:1133-1138` explicitly says this is not actual speaker start time. `src/alan/audio_engine.py:1194-1211` provides `register_playback_start()` / `register_playback_frames()`, but `voice.py` never calls them.
- **Scenario / reproduction:** Under buffering or slow sidecar delivery, echo-cancellation and “is Alan speaking” timing decisions use submission time instead of playback time.
- **Fix:** Wire sidecar `playback.started` and frames-consumed events into the playback timeline APIs, or remove AEC-timing claims until real callbacks exist.

#### M14. Config, comments, docs, and launcher describe different backends and voice states

- **Evidence:** `config/settings.toml:345-351` says microphone input is “intentionally left off” while `enabled = true` at `351`; line 347 says replies are spoken through Piper, but `scripts/tts-serve.ps1:19` launches `src\tts_server.py`, whose header/model are OmniVoice (`tts_server.py:1,70,124,139`) while `tts_server_piper.py` exists unused by that script. `tts_server.py:51` says `[voice] ships with tts_enabled = false`; live value is `true` (`settings.toml:373`). `docs/integrations/whisper.md:75,87` says `small.pt`; config uses `tiny.en.pt` (`settings.toml:353`). `settings.toml:370` hardcodes input device `8`.
- **Scenario / reproduction:** An operator trusting the comment expects Piper and disabled mic, then sees a large OmniVoice load and an enabled microphone; on another machine device index 8 does not exist.
- **Fix:** Align defaults, comments, and docs with the selected backend; make backend explicit in config/launcher; replace hardcoded device 8 with discovery/validation.

#### M15. Documentation and runtime error strings reference scripts that do not exist

- **Evidence:** TTS docs reference `scripts\setup-tts.ps1`, `scripts\pull-tts-voice.ps1`, `scripts\pull-tts-model.ps1` (`docs/integrations/tts.md:33-36,47-49,63-64,89,326-327`); `src/pull_tts_model.py:3` references `scripts\pull-tts-model.ps1`. STT docs reference `scripts\setup-whisper.ps1` and `scripts\pull-stt-model.ps1` (`docs/integrations/whisper.md:19,29-30,113,117`); `src/alan/voice.py:170` tells users to run `setup-whisper.ps1`; `src/whisper_recorder.py:563` references `scripts\voice-levels.ps1`. Actual `scripts/*.ps1` inventory is only `whisper-serve.ps1`, `tts-serve.ps1`, `setup-audio.ps1`, `phone-gate.ps1`, `audio-serve.ps1`, `alan-desktop.ps1`.
- **Scenario / reproduction:** On a fresh or broken install, none of the documented recovery steps can be followed because the scripts are absent.
- **Fix:** Add the scripts or update every doc/error string to the actual supported procedure.

#### M16. `MAX_CHARS` configuration is inconsistent across engines and client

- **Evidence:** `src/tts_server.py:81` hardcodes `MAX_CHARS = 1200`; `src/tts_server_piper.py:106` and `src/tts_server_qwen3.py:96` read `TTS_MAX_CHARS`; `src/alan/voice.py:807-811` hardcodes `MAX_SPEECH_CHARS = 1200`.
- **Scenario / reproduction:** An operator raises `TTS_MAX_CHARS` for Piper/Qwen3; the client still splits at 1200 and OmniVoice still rejects above 1200, producing engine-dependent behavior.
- **Fix:** Read one shared env/config value everywhere or expose the effective cap via `/ready` and have the client use it.

#### M17. Markdown fence cleanup can delete large spans of answer text

- **Evidence:** `src/alan/voice.py:771-786` uses `r"```.*?```"` with `re.DOTALL`; `797-804` applies it to every reply.
- **Scenario / reproduction:** An odd number of fences causes the regex to remove everything between fences, potentially deleting real prose from what is spoken.
- **Fix:** Replace with a line-based fence state machine that removes only balanced fenced blocks. **Open question:** no concrete model output was found proving this triggers in practice.

#### M18. Speech/coordinator/engine wiring depends on mutating private fields after construction

- **Evidence:** `src/alan/desktop/window.py:121-144` and `window_neon.py:219-246` construct `SpeechOutput` with `coordinator=None, engine=None`, then assign `_coordinator` and `_engine` after `AudioEngine.start()`. `speech_output.py:203-208` creates the global singleton with neither dependency.
- **Scenario / reproduction:** A reply emitted before wiring, or after a failed `AudioEngine.start()` (`window_neon.py:234-240`), runs with no engine and produces silence; a private field rename breaks both desktops without a type error.
- **Fix:** Construct `SpeechOutput` only after dependencies exist and pass them through the constructor or explicit setters; add a test forbidding private-field assignment.

#### M19. Neon Stop/Cancel never stops speech

- **Evidence:** `/api/voice/stop` (`neon_server.py:1878-1916`) only writes the recorder control file. UI `requestVoiceStop()` (`resources/neon/index.html:923-947`) returns immediately unless `micListening` is true, and the mic is disabled while speaking (`987-990`). Grep found no `speech_output.stop(` call in `src`.
- **Scenario / reproduction:** During a long reply, the user cannot barge in; Stop/Cancel affects capture only and the mic stays disabled for the full answer.
- **Fix:** Add `/api/tts/stop` or extend `/api/voice/stop` to call `SpeechOutput.stop()`, enable the control during playback, and pair it with the cancellable `_say()` from H4.

#### M20. Global `SpeechOutput` silently keeps stale settings

- **Evidence:** `src/alan/speech_output.py:203-208` creates the singleton once; `tests/test_speech_output.py:78-81` asserts a later call with different settings returns the same instance.
- **Scenario / reproduction:** A UI toggle or config reload changing `tts_enabled`, `tts_base_url`, or `tts_timeout` has no effect on the existing desktop instance.
- **Fix:** Refresh settings on the cached instance or key the singleton by settings identity.

#### M21. Tests encode or mask several of the above flaws

- **Evidence:** `tests/test_speech_output.py:31-39` checks queue/flag behavior only; `:45-48` fakes `_say` with a `tts_play` parameter the real function lacks; `:78-81` codifies stale settings. `tests/test_voice_tts_reference.py:137-143` has a test named “say with engine submits to buffer” that never calls `say()` and only asserts zero frames. `tests/test_tts.py:682-699` codifies partial success as `True`. Grep found no `health_check`, `tts-serve`, or `TTS_MAX_SECONDS` coverage and no Qwen3 TTS test file. STT tests mock the transport they need to catch H1/H2/H3/H10: `tests/test_whisper_transport.py`, `tests/test_neon_mic_flow.py`, `tests/test_desktop_voice_cancellation.py`.
- **Fix:** Add integration tests using the real `voice.say` signature, a fake audio sidecar verifying `playback.start` and PCM delivery, real transcript drain, control-file precedence, buffer locking, health checks, stop/preemption races, and server deadline behavior.

---

### LOW

#### L1. Engine STT “heard nothing” diagnostic hardcodes peak as 0

- **Evidence:** `src/alan/voice.py:621-631` computes `peak`; `676-681` prints `the loudest frame reached {0}`.
- **Impact:** Muted/wrong-microphone troubleshooting is actively misleading on the engine path.
- **Fix:** Track and interpolate the measured `peak_level`.

#### L2. WebSocket close frame is never sent; teardown has an unlocked race

- **Evidence:** `src/alan/audio_ws_client.py:291-307` sets `_closed` at `295` before sending `OPCODE_CLOSE` at `299`; `_send_frame` raises at `168-171` when closed, and the exception is swallowed. `_sock = None` at `306` happens without `_send_lock`, while `_send_frame` checks `_sock` at `170` outside the lock it takes at `187`.
- **Impact:** Sidecar sees an abrupt TCP close; a concurrent send can surface an unexpected `AttributeError`.
- **Fix:** Send the close frame before setting `_closed`; null `_sock` under `_send_lock`; normalize a closed socket to `WebSocketError`.

#### L3. Bytes after the HTTP upgrade header are discarded

- **Evidence:** `src/alan/audio_ws_client.py:120-132` does `head, _ = response.split(b"\r\n\r\n", 1)` and drops the tail before starting the reader at `149-150`.
- **Impact:** A server that coalesces a WebSocket frame with its 101 response loses that frame.
- **Fix:** Buffer and feed the remainder into the frame reader.

#### L4. STT API key is passed as a recorder CLI argument

- **Evidence:** `src/alan/voice.py:222-223` appends `--api-key` to argv read at `src/whisper_recorder.py:70`.
- **Impact:** If a key is configured, it is visible in local process listings. Latent here because the key is empty.
- **Fix:** Pass via environment variable or a protected file and delete from argv.

#### L5. Unused capture-limit constant

- **Evidence:** `src/alan/audio_engine.py:215-216` defines `_capture_max_buffer_seconds = 2.0`; eviction uses `_max_reference_seconds = 10.0` at `1096-1097`.
- **Impact:** Reviewers reason about a 2-second buffer while the real retention is 10 seconds, compounding H3.
- **Fix:** Remove the dead constant or use it consistently.

#### L6. Stray backup file in live source tree

- **Evidence:** Grep found `src/alan/speech_output.py.bak` alongside `speech_output.py`.
- **Impact:** Not imported and not a runtime defect, but it is stale source in the live package and can mislead searches/reviews.
- **Fix:** Remove it or move historical copies outside `src/alan`.

---

## 4. Cross-cutting observations

1. **False success is the systemic bug.** TTS and STT both return success/empty results without verifying delivery: `say()` returns `True` without a playback session, `listen_via_engine()` returns `""` after discarding finals, and audio reservations return `True` when the sidecar is unreachable.
2. **Logical guards are mistaken for physical guarantees.** `AudioCoordinator`, `acquire_cross_process_lock()`, and `AudioEngine.reserve_*()` all track state locally; only the sidecar owns devices, and most live paths never connect it.
3. **Documentation has drifted further than code.** Docs describe Piper, `-Engine/-Voice/-Stop/-Status`, a 240-second readiness wait, and setup/download scripts that are not shipped. Comments describe a mic-off/Piper config while the live settings are mic-on and the launcher selects OmniVoice.
4. **The sidecars themselves look comparatively healthy.** Whisper answered `/ready` with its model loaded; Piper logs show successful `/synthesize` calls; the audio sidecar is alive on 8183. The failures are in wiring, lifecycle, and result contracts.
5. **Tests protect the shapes, not the behavior.** Mocks accept parameters the real functions lack and assert flags rather than audio frames or transcripts.

---

## 5. Recommended remediation order

1. **C1 + C2**: make TTS actually open a playback session and never report success without an output path.
2. **H1 + H2 + H3**: fix final-transcript handling and buffer locking before touching UX.
3. **H4 + M19 + H6**: make stop/barge-in real and make echo guards fail closed.
4. **H7 + H8**: implement real cross-process ownership and make status reflect 8183, not just 8181.
5. **H5 + L4**: fix the API-key plumbing and stop putting keys in argv.
6. **M2, M3, M9, M14, M15**: repair health checks, remove unimplemented API claims, poll readiness, and align docs/scripts/config.
7. **M21**: replace mock-shaped tests with end-to-end fake-sidecar tests so these regressions cannot return.

---

## 6. Complete scan inventory

### Source files read or targeted

| File | Purpose in audit |
|---|---|
| `src/alan/voice.py` | TTS client, STT recorder/engine transports, readiness, chunking, playback, markdown cleanup, AEC timestamps |
| `src/alan/speech_output.py` | TTS queue, priority, stop, health check, singleton, coordinator use |
| `src/alan/speech_output.py.bak` | Historical copy noticed during grep; not imported |
| `src/alan/cli.py` | `_speak()` one-shot/voice-mode call site, mic reservation comments |
| `src/alan/config.py` | `VoiceSettings` defaults, timeouts, `MAX_SPEECH_CHARS`, referenced helper scripts |
| `src/alan/audio_engine.py` | Sidecar connection, mic/TTS reservation, capture/output buffers, cross-process shim, playback timeline |
| `src/alan/audio_coordinator.py` | Logical mic/TTS mutual exclusion |
| `src/alan/audio_ws_client.py` | Stdlib WebSocket client used by the engine STT path |
| `src/alan/runtime.py` | Doctor/status speech description call site |
| `src/alan/desktop/bridge.py` | Desktop GUI bridge referenced by integration lane |
| `src/alan/desktop/main.py`, `main_tk.py`, `window.py`, `window_tk.py`, `window_neon.py` | Desktop entrypoints, SpeechOutput/audio wiring, TTS sidecar launch |
| `src/alan/desktop/neon_server.py` | `/api/voice/*`, speaking guards, listen/stop/test-device endpoints, reply-speak call |
| `src/alan/desktop/resources/neon/index.html` | Mic button state, Stop/Cancel UI, speaking-state handling |
| `src/whisper_recorder.py` | Push-to-talk recorder, control file, VAD, final drain, API key argv |
| `src/audio_sidecar.py` | WebSocket protocol, playback/capture session ownership, PCM forwarding rules |
| `src/tts_server.py` | OmniVoice sidecar: caps, global lock, routes, `/ready` payload |
| `src/tts_server_piper.py` | Piper sidecar: caps, global lock, routes, `/ready` payload |
| `src/tts_server_qwen3.py` | Qwen3-TTS sidecar: caps, global lock, routes, `/ready` payload |
| `src/pull_tts_model.py` | OmniVoice model downloader and script reference |

### Scripts, launchers, config, and docs

| File | Purpose in audit |
|---|---|
| `scripts/tts-serve.ps1` | Actual TTS launcher: parameters, port handling, job object, readiness wait |
| `scripts/whisper-serve.ps1` | Whisper sidecar launcher |
| `scripts/audio-serve.ps1` | Audio I/O sidecar launcher |
| `scripts/alan-desktop.ps1` | Desktop launcher, service reuse/cleanup, launcher logs |
| `scripts/setup-audio.ps1`, `scripts/phone-gate.ps1` | Inventory only; unrelated to voice findings |
| `scripts/*.ps1` glob | Confirmed the documented setup/pull/voice-level scripts are absent |
| `config/settings.toml` | Live `[voice]` settings and comments; no secret values read or printed |
| `docs/integrations/tts.md` | TTS setup, lifecycle, protocol, troubleshooting contract |
| `docs/integrations/whisper.md` | STT setup, latency table, troubleshooting contract |
| `docs/ARCHITECTURE.md`, `docs/development/MASTER_MISSION_FINAL_REPORT.md` | Historical/architecture context for audio ownership |
| `Alan.cmd`, `run_desktop.py`, `run_desktop_neon.py` | Launcher consistency checks |

### Logs and runtime artifacts inspected

| Artifact | Purpose in audit |
|---|---|
| `data/logs/alan-launcher.log` | Sidecar reuse/start/stop lifecycle and port ownership evidence |
| `data/logs/alan-launcher-piper-20261128-145628.err.log` | Piper startup and synthesize success |
| `data/logs/alan-launcher-piper-20261128-135340.err.log` | Piper startup and synthesize success |
| `audio-thread-exception.log`, `audio-handshake-test.log` | Earlier audio reader-thread/handshake diagnostics |
| `src/supervisor.log` | Runtime restart history context |
| `**/*.log` glob | Located the relevant log set; vendor/research logs excluded from findings |

### Tests inspected

| File | Purpose in audit |
|---|---|
| `tests/test_tts.py` | TTS client contract, chunking, partial-success behavior |
| `tests/test_tts_piper.py` | Piper wire contract |
| `tests/test_voice_tts_reference.py` | `_play`/AudioEngine reference-buffer tests |
| `tests/test_speech_output.py` | Queue flags, fake `_say`, singleton behavior |
| `tests/test_desktop_tts_integration.py`, `tests/test_desktop_tts_failure_graceful.py`, `tests/test_desktop_voice_integration.py`, `tests/test_desktop_voice_cancellation.py` | Desktop TTS/voice wiring and cancellation coverage |
| `tests/test_voice.py` | `_play` warning behavior and resampling/error tests |
| `tests/test_whisper_transport.py` | Mocked WebSocket/engine STT transport tests |
| `tests/test_neon_mic_flow.py` | Neon mic flow, speaking 409, stop mode validation |
| `tests/test_audio_engine.py`, `tests/test_audio_engine_cross_process.py`, `tests/test_audio_engine_duplex.py` | Buffer/reservation/cross-process shim tests |
| `tests/test_audio_coordinator.py`, `tests/test_audio_coordinator_integration.py` | Coordinator ownership tests |
| `tests/test_audio_sidecar_protocol.py` | Audio sidecar protocol/reservation references |
| `tests/test_alan_desktop_launcher.py`, `tests/test_desktop_startup.py`, `tests/test_desktop_neon_speech.py`, `tests/test_desktop_speech.py`, `tests/test_desktop_approvals.py`, `tests/test_desktop_secrets.py` | Incidental grep hits during launcher/speech sweep |
| `tests/test_phase_6_reliability.py`, `tests/test_whisper_transport.py` | Incidental `health_check`/`max_seconds` grep hits |

### Commands and checks run

- Process inventory: `Get-Process | Where-Object { $_.ProcessName -match 'python|pythonw|whisper|piper|ollama|node|ffmpeg' }`
- Port inventory: `Get-NetTCPConnection -State Listen` filtered to voice/backend ports `8181`, `8182`, `8183`, `8177`, `8178`, `8765`, `8766`, `8767`, `8768`, `5000`, `8080`, `11434`
- Sanitized process command lines via `Get-CimInstance Win32_Process` with token redaction
- HTTP probes of `/ready`, `/health`, `/status` on ports 8181, 8182, 8183
- Launcher-log filtering for `piper|tts|audio|whisper|port plan|desktop exited|cleanup`
- Direct reads of the source/test/doc/log files listed above
- Targeted greps for missing scripts, `reserve_tts(`, `speech_output.stop(`, `health_check(`, ports, API-key handling, and config drift
- Globs for `.codegraph/**`, `**/*tts*`, `**/*stt*`, `**/*whisper*`, `scripts/*.ps1`, `**/*.log`

### Explicitly excluded or not opened

- `config/.env`, `config/custom_providers.json`, and any credential values.
- `alan-research/**` and `vendor/**` source trees (third-party/research code, not Alan's live implementation).
- `_backup_*` directories, except one historical grep reference to `_backup_mic_fix/src/alan/speech_output.py`; no findings rely on backup content.
- Binary model files, voice files, and recorded audio.
- No live microphone capture and no TTS playback were triggered during this audit.

---

## 7. Open questions

- Whether real assistant replies produce unbalanced markdown fences often enough for M17 to be user-visible.
- Whether the underlying OmniVoice/Piper/Qwen3 generation APIs can be cancelled; if not, M7 must be documented as advisory and enforced at a worker/process boundary.
- Whether `[voice] enabled = true` is intentional despite `settings.toml:348` saying input is “intentionally left off.”
- Whether any deployment expects the recorder subprocess API key to be required; H5 is structurally a defect regardless.
- Whether the missing setup/pull/voice-level scripts exist outside this checkout (for example in an installer package); they are absent from `C:\work\Alan\scripts`.

---

**End of report.**
