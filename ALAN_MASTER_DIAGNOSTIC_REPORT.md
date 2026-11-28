# ALAN MASTER LIVE RUNTIME & ARCHITECTURE DIAGNOSTIC REPORT

**Investigation type:** READ-ONLY forensic diagnostic  
**Repository:** `C:\work\Alan`  
**Investigation date:** 2026-11-19  
**Report file:** `C:\work\Alan\ALAN_MASTER_DIAGNOSTIC_REPORT.md`  
**Was Alan running during investigation:** NO  
**Live provider/model verification:** UNAVAILABLE (application not running)

---

## 1. EXECUTIVE SUMMARY

Alan's desktop application is **not running** at the time of this investigation. No `run_desktop_neon.py` process, no Qt WebEngine process, and no listener on port 8767 (Alan's desktop HTTP API) were found. The application's desktop process has exited, leaving behind an orphaned TTS sidecar (Piper, PID 1888) on port 8182 whose parent process is gone.

Key findings:
- The desktop process is absent; port 8767 has no listener.
- A TTS sidecar (PID 1888, `env\tts\python\python.exe`, port 8182) survives as an orphan after its parent exited.
- The launcher `launch-alan.bat` invokes `.venv\Scripts\python.exe`, but a historical observation showed a second instance running under the system `Python312\python.exe` as a child of the first.
- `run_desktop_neon.py` IS correctly guarded by `if __name__ == "__main__"`.
- Persistent event tracing (`attach_trace`) is **disabled by default** (`build_runtime` defaults to `attach_trace=False`), and the CLI is the only surface that enables it (`attach_trace=True`). The desktop does NOT enable it.
- Persistent traces exist in `data\logs\events.jsonl` (last modified 2026-10-11) — from prior CLI runs, not the desktop.
- Provider routing: `provider = "auto"`; cloud providers (priority 0) outrank local Ollama (priority 10); Ollama is running on port 11434 (`ollama.exe`, PID 23836).
- No tests exist for the desktop startup lifecycle, HTTP server port binding, process shutdown, or TTS sidecar lifecycle.
- The `MODEL_COMPLETION_FAILED` event does NOT include the attempted model in its payload (unlike `MODEL_COMPLETED` which includes `model`).

The desktop appears operationally unreliable: startup can silently swallow exceptions (`init_alan()` catches all exceptions and prints), the server binding has no try/except around `ThreadingHTTPServer` construction, subscriber exceptions are swallowed by the event bus, and shutdown relies on `closeEvent` which may not fire if the process is killed.

---

## 2. ENVIRONMENT AND PROCESS SNAPSHOT

### 2.1 Baseline

| Item | Value |
|------|-------|
| Current date/time | 2026-11-19 14:44:38 |
| Windows version | Microsoft Windows 11 Pro N, Build 26300, 64-bit |
| Repository path | C:\work\Alan |
| Git branch | python-core |
| Latest commit hash | 4d97325 |
| Latest commit message | feat(multica): integrate multica agent management into Alan |
| Git working-tree status | Modified files present (33 tracked + untracked) |
| Python interpreter | C:\Users\joshi\AppData\Local\Programs\Python\Python312\python.exe (3.12.10) |
| Alan venv interpreter | C:\work\Alan\.venv\Scripts\python.exe |
| TTS sidecar interpreter | C:\work\Alan\env\tts\python\python.exe |
| Desktop launcher | C:\Users\joshi\AppData\Local\PhoneBox\launch-alan.bat |

### 2.2 Git working-tree status

33 files modified, plus untracked files including test additions, fix scripts, docs, and brag-plan.md. Notable modified files include config/settings.toml, src/alan/assistant.py, src/alan/cli.py, src/alan/config.py, src/alan/core/events.py, src/alan/core/orchestrator.py, src/alan/desktop/neon_server.py, src/alan/desktop/window_neon.py, src/alan/llm/cloud.py, src/alan/llm/local.py, src/alan/models/router.py, src/alan/runtime.py, src/alan/voice.py, and multiple test files.

### 2.3 Launcher configuration

launch-alan.bat (2 lines):
1. cd /d C:\work\Alan
2. "C:\work\Alan\.venv\Scripts\python.exe" "C:\work\Alan\run_desktop_neon.py"

The launcher uses the Alan venv interpreter (C:\work\Alan\.venv\Scripts\python.exe), NOT the system Python 3.12.

### 2.4 run_desktop_neon.py

Correctly guarded by `if __name__ == "__main__": main()`. Creates QApplication, constructs AlanNeonWindow, calls window.show(), then sys.exit(app.exec()). No multiprocessing usage in the launcher.

---

## 3. PROCESS TREE AND UNEXPLAINED PROCESSES

### 3.1 Process snapshot at investigation time (2026-11-19 14:44)

Alan desktop processes: **NONE running**.

Relevant processes observed:

| PID | Name | Path | Parent PID | Start Time | Notes |
|-----|------|------|------------|------------|-------|
| 1888 | python | C:\work\Alan\env\tts\python\python.exe | (gone; was 22680) | 2026-11-19 01:33:01 PM | TTS Piper sidecar; **ORPHAN** |
| 23836 | ollama | C:\Users\joshi\AppData\Local\Programs\Ollama\ollama.exe | - | 2026-11-19 01:07:40 PM | Ollama model server |
| 24564 | ollama app | ...\Ollama\ollama app.exe | - | 2026-11-19 01:07:39 PM | Ollama GUI tray |
| 24152 | PhoneBoxAgent | ...\PhoneBox\app\PhoneBoxAgent.exe | - | 2026-11-19 01:07:42 PM | PhoneBox, port 8765 |
| 7436 | python | ...\uv\cache\...\python.exe | - | 02:44:42 PM | uv/unrelated |
| 8616 | python | ...\uv\python\cpython-3.13...\python.exe | - | 02:44:42 PM | uv/unrelated |

No `run_desktop_neon.py`, no `alan.desktop`, no QtWebEngineProcess, no `cmd.exe` child of the launcher are running.

### 3.2 Historical observation (from prior investigation)

```text
launch-alan.bat
└── cmd.exe
    └── python.exe
        C:\work\Alan\.venv\Scripts\python.exe
        C:\work\Alan\run_desktop_neon.py

        └── python.exe
            C:\Users\joshi\AppData\Local\Programs\Python\Python312\python.exe
            C:\work\Alan\run_desktop_neon.py
```

The second Python process (system Python 3.12) was recorded as a child of the first (venv Python). Both were executing `run_desktop_neon.py`.

Later observation: previous desktop process IDs were no longer present. The Piper sidecar (PID 1888) remained with parent PID 22680 (no longer found).

### 3.3 Answer: Why two Python processes executing the same entry point?

Source-code evidence: `run_desktop_neon.py` has NO multiprocessing usage, NO `subprocess.Popen` of itself, and IS correctly guarded by `if __name__ == "__main__"`. Nothing in the launcher or entry point spawns a child Python re-running the same script.

Inference: The second process was likely **not** spawned by Alan's own code. Possible explanations (unverified):
1. A wrapper/launcher (e.g., PhoneBox launcher, or a process supervisor) re-launched the script under a different interpreter.
2. A Windows multiprocessing spawn from some other component (PySide6 Qt WebEngine subprocess, or a tool) re-executed the entry point — but no such call exists in the inspected code.
3. An external process manager or the user manually started a second instance.

Confidence: Low — no code evidence supports self-spawning; origin of the second process could not be determined from source alone.

### 3.4 Answer: Why did the main desktop process disappear?

Direct evidence: No `run_desktop_neon.py` process is running at investigation time. The process tree from the earlier observation is gone.

Possible causes (source-code evidence):
- `init_alan()` wraps `Alan(confirmer=...)` in `try/except Exception` and only prints — if `Alan()` construction fails, the window still continues to `start_server()`. But if QApplication creation or window construction fails earlier, the process exits.
- `start_server()` constructs `ThreadingHTTPServer(("127.0.0.1", 8767), ...)` with **no try/except**. If port 8767 is already bound, this raises `OSError` and would propagate up through `AlanNeonWindow.__init__`, potentially crashing the window constructor and the app.
- `closeEvent()` stops the TTS sidecar, scheduler, telegram, and HTTP server — but only fires on a graceful window close. If the process is killed (task manager, crash, parent exiting), `closeEvent` may not run.

Confidence: Medium — port binding failure is a plausible crash point, but no live crash evidence was captured.

### 3.5 Answer: Why might the Piper sidecar remain after its parent disappears?

Direct evidence: `_start_tts_sidecar()` uses `subprocess.Popen` with `creationflags=CREATE_NEW_PROCESS_GROUP`. The TTS sidecar is launched in a **new process group**, detached from the parent's console. The `_stop_tts_sidecar()` method only runs in `closeEvent()`, which requires a graceful window close. If the parent process exits ungracefully (crash, kill, parent exits), `_stop_tts_sidecar()` never runs, and the sidecar continues as an orphan.

The sidecar's own `tts-serve.ps1` script writes a PID file (`data\logs\tts\tts.pid`) containing `1888`, matching the running process. The sidecar log and error files are empty (0 bytes).

Confidence: High — code evidence clearly shows the sidecar is detached and only stopped on graceful close.

### 3.6 Are child processes terminated correctly when Alan exits?

Only on graceful close via `closeEvent()`. The `_stop_tts_sidecar()` calls `proc.terminate()` then `proc.kill()` after a 3s timeout. The HTTP server is shut down via `httpd.shutdown()`. Scheduler and telegram are stopped.

If the process is killed ungracefully, none of these run. The TTS sidecar (new process group) survives.

Confidence: High — shutdown is conditional on `closeEvent` firing.

---

## 4. DESKTOP STARTUP LIFECYCLE

### 4.1 Startup sequence (source evidence)

```
PhoneBox launcher
    -> launch-alan.bat
        -> .venv\Scripts\python.exe run_desktop_neon.py
            -> QApplication(sys.argv)
            -> AlanNeonWindow()
                -> init_alan()
                    -> ApprovalBridge()
                    -> Alan(confirmer=...)          [try/except catches all]
                    -> SpeechOutput(load_settings().voice)
                -> start_server(self.alan, 8767)
                    -> ThreadingHTTPServer(("127.0.0.1", 8767), NeonHandler)  [no try/except]
                    -> daemon thread: httpd.serve_forever()
                -> view.load(http://127.0.0.1:8767/)
                -> _start_tts_sidecar()              [subprocess.Popen, detached]
                -> bus.subscribe("task.finished"/"task.failed")
                -> start_scheduler()  [try/except]
                -> start_telegram()  [try/except]
            -> window.show()
            -> app.exec()
```

### 4.2 Does Alan reach start_server() during startup?

Source evidence: `window_neon.py` line 42 calls `self.httpd, self.port = start_server(self.alan, self.port)` unconditionally after `init_alan()`. However, `init_alan()` wraps `Alan()` construction in `try/except Exception` and only prints an error. If `Alan()` construction fails, `self.alan` remains `None`, but `start_server()` is still called with `alan=None`.

### 4.3 Can init_alan() fail before server creation?

Yes. `Alan(confirmer=self.approvals.confirm)` calls `build_runtime()` which:
- Builds the router (`build_router`) — probes each provider's `available()`. Ollama on port 11435 (per settings) or 11434 (per actual running process).
- Builds memory provider, gate, tools, orchestrator, etc.

If any of these fail with a non-ProviderError exception, it propagates up through `Alan.__init__` and is caught by `init_alan()`'s `except Exception as e: print(...)`. The error is printed to stdout (console), not to a log file. The window continues with `self.alan = None`.

### 4.4 Can SpeechOutput initialization or TTS startup interrupt construction?

`SpeechOutput(load_settings().voice)` — constructs a SpeechOutput object (no sidecar start yet). `_start_tts_sidecar()` is called AFTER `start_server()` and `view.load()`. TTS startup failures are caught and printed, not fatal.

### 4.5 Can another server already occupy port 8767?

At investigation time: port 8767 is NOT listening. No conflict observed. However, `start_server()` has **no try/except** around `ThreadingHTTPServer` construction. If port 8767 were occupied, an `OSError` would propagate and crash the window constructor (no handler catches it in `__init__`).

### 4.6 Are binding exceptions caught and reported?

**No.** `neon_server.py` `start_server()` (lines 775-780):
```python
def start_server(alan, port=PORT):
    NeonHandler.alan = alan
    httpd = ThreadingHTTPServer(("127.0.0.1", port), NeonHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port
```
No try/except. A bind failure raises `OSError` uncaught.

### 4.7 Is the server thread alive after initialization?

Cannot be verified — the server is not running. The thread is `daemon=True`, so it dies when the main process exits.

### 4.8 Does the server have a proper shutdown procedure?

Yes, in `closeEvent()` (lines 167-171): `self.httpd.shutdown()` wrapped in try/except. But only runs on graceful close.

### 4.9 Is the HTTP server ever stopped unintentionally?

No evidence of unintended stop in source. However, if `start_server()` raises (port bind failure), no server is ever created.

### 4.10 Does the Qt WebEngine window successfully load the local URL?

Cannot be verified — no desktop process running. The `view.load(QUrl(...))` is called after `start_server()`. If the server failed to bind, the URL would not load.

### 4.11 Is the HTTP server running in the same process as the GUI?

Yes — `start_server()` is called in the same `AlanNeonWindow.__init__`, and the server thread is a daemon thread within the same process.

### 4.12 Uncaught/silently swallowed exceptions

- `init_alan()`: `except Exception as e: print(...)` — swallows Alan construction errors, continues with `self.alan = None`.
- `window_neon.py` lines 72-93: `bus.subscribe` and `start_scheduler`/`start_telegram` all wrapped in `try/except: pass` — failures silently swallowed.
- `closeEvent()`: `stop_scheduler`, `stop_telegram`, `httpd.shutdown` all wrapped in `try/except: pass`.
- EventBus `emit()` (events.py line 179-184): subscriber exceptions are caught with bare `except: continue` — observer failures silently discarded.
- `NeonHandler.log_message` (line 734-735): `pass` — all HTTP access logging is discarded.

---

## 5. HTTP SERVER AND PORT DIAGNOSTICS

### 5.1 Listener port mapping (observed at investigation time)

| Port | Owner Process | Owner Name | Is Alan? |
|------|--------------|------------|----------|
| 8767 | — (none) | — | NO — expected Alan desktop API, NOT listening |
| 8765 | PID 24152 | PhoneBoxAgent.exe | NO — PhoneBox, not Alan |
| 8182 | PID 1888 | python.exe (env\tts\python) | NO — Piper TTS sidecar |
| 11434 | PID 23836 | ollama.exe | NO — Ollama model server (settings say 11435, actual is 11434) |

Port 8767 (Alan's expected desktop API) has **no listener**.

### 5.2 Does Alan reach start_server() during startup?

Source evidence: Yes, `window_neon.py` line 42 calls it unconditionally after `init_alan()`. But if `init_alan()` fails such that an exception propagates out of `AlanNeonWindow.__init__`, `start_server()` is never reached. Given `init_alan()` catches all exceptions from `Alan()` construction, execution typically continues to `start_server()`.

### 5.3 Port 8767 not listening — root cause

Since no desktop process is running, `start_server()` was never executed in the current session. The process exited before or during startup, or was never started in this session. No bind conflict exists (port is free).

### 5.4 /api/status, /api/model, /api/tools endpoints

These endpoints exist in `NeonHandler.do_GET` (lines 116-190) but cannot be queried — the server is not running. They would return `alan.runtime.status()`, `alan.describe()`, and tool names respectively, gated by `_alan_lock` and returning error text if `alan is None`.

### 5.5 Is the server in the same process as the GUI?

Yes — confirmed by source: `start_server()` is called within `AlanNeonWindow.__init__`, and `httpd.shutdown()` is called in `closeEvent()` of the same window object.

---

## 6. LOGGING AND PERSISTENT TRACING FINDINGS

### 6.1 Where Alan stores diagnostics

`config.py` line 35: `LOG_DIR: Path = DATA_DIR / "logs"` → `C:\work\Alan\data\logs`.

Logging infrastructure:
- `logging` module is imported in `speech_output.py` (line 16) with `logger = logging.getLogger(__name__)` — used for speech dispatch info/warnings only.
- `NeonHandler.log_message` (neon_server.py line 734): `pass` — all HTTP server access logging is **discarded**.
- No `logging.basicConfig()`, `FileHandler`, `RotatingFileHandler`, or `TimedRotatingFileHandler` found anywhere in the source.
- No application-wide logger initialization found.

### 6.2 Persistent event tracing

`runtime.py` `build_runtime()` (lines 542-546):
```python
trace_path: Path | None = None
if attach_trace:
    trace = JsonlTrace(LOG_DIR / trace_name)
    trace.attach(bus)
    trace_path = trace.path
```
Default: `attach_trace=False`. The CLI (`cli.py` line 1201) calls `build_runtime(attach_trace=True)`. The **desktop does NOT** call `build_runtime` with `attach_trace=True` — `window_neon.py` constructs `Alan(confirmer=...)` which calls `build_runtime(settings)` with default `attach_trace=False`.

### 6.3 Existing log files

| File | Size | Last Modified |
|------|------|---------------|
| data\logs\events.jsonl | 461,297 bytes | 2026-10-11 08:40:35 AM |
| data\logs\ollama-11435.err | 854,490 bytes | 2026-10-05 12:15:38 PM |
| data\logs\ollama-11435.log | 149,801 bytes | 2026-10-05 12:18:45 PM |
| data\logs\testrun.log | 4,814 bytes | 2026-10-21 01:56:55 PM |
| data\logs\testrun2.log | 2,498 bytes | 2026-10-21 01:58:18 PM |
| data\logs\testrun3.log | 2,488 bytes | 2026-10-21 02:21:41 PM |
| data\logs\tts\tts.log | 0 bytes | 2026-11-19 01:33:01 PM |
| data\logs\tts\tts.err.log | 0 bytes | 2026-11-19 01:33:01 PM |
| data\logs\tts\tts.pid | 6 bytes | 2026-11-19 01:33:01 PM (contains "1888") |

### 6.4 Event history content

`events.jsonl` tail entries are all `scheduler.stopped` events from 2026-10-11 through 2026-11-10. These are from prior CLI/runtime runs, NOT the desktop. The most recent entries are ~1 month old.

### 6.5 Are startup errors written to disk?

**No.** `init_alan()` uses `print()` (console only). No logging handler writes to disk. If the desktop crashes during startup, the error goes to the console (which may not be visible if launched without a console).

### 6.6 Are model-generation errors written to disk?

**No.** Model errors are emitted as `Events.MODEL_FAILED` / `Events.MODEL_COMPLETION_FAILED` on the in-memory EventBus, but without `attach_trace=True` they are never persisted to `events.jsonl`. The desktop does not enable `attach_trace`.

### 6.7 Is there persistent event history?

Yes — `events.jsonl` exists from prior CLI runs, but it is not populated by the desktop. The desktop's in-memory EventBus holds up to 2,000 events (deque maxlen), all lost on exit.

### 6.8 Can the user retrieve an error after a crash?

**Not from the desktop.** Without `attach_trace`, no persistent trace exists for desktop sessions. The user would need to check the console (if visible) or reconstruct from source.

### 6.9 Are diagnostic errors silently discarded?

Yes — multiple locations:
- EventBus subscriber exceptions: `except: continue` (events.py line 182-184)
- `NeonHandler.log_message`: `pass` (line 735)
- `init_alan()`: `print()` only, no disk write
- `closeEvent()`: all shutdown errors swallowed in `try/except: pass`

---

## 7. PROVIDER AND MODEL ROUTING ANALYSIS

### 7.1 Configured provider (settings.toml)

`[alan] provider = "auto"` — registers every backend with a key or running, in order:
- openai → anthropic → groq → openrouter → ollama

Provider priorities (from settings.toml and config.py defaults):
| Provider | Model | Priority | Categories | Local? |
|----------|-------|----------|------------|--------|
| openai | gpt-4o-mini | 0 | general, fast, coding | No |
| anthropic | claude-3-5-sonnet-latest | 0 | general, fast, coding | No |
| groq | qwen/qwen3.8-27b | 0 | general, fast, coding | No |
| openrouter | nvidia/nemotron-3-ultra-550b-a55b:free | 0 | general, reasoning, coding | No |
| ollama | qwen2.5:1.5b | 10 | general, fast | Yes |

Lower priority wins. Cloud providers (0) outrank local Ollama (10). So **configured behavior**: if any cloud key is present, a cloud model answers; Ollama is a fallback.

### 7.2 Available provider

Router's `build_router()` (runtime.py lines 405-474): iterates provider names, constructs each via `_construct()`, calls `provider.available()`, and only adds providers that return `ok=True`. Unavailable providers are skipped with a problem note.

At investigation time:
- Ollama IS running (port 11434, PID 23836). Note: settings.toml says port 11435, but actual Ollama is on 11434. The provider's `available()` probes `self.base_url` (11435 from settings) — **mismatch possible**. Ollama's `_list_models()` checks `listening_on(host, port)` then queries `/api/tags`. If the port in settings (11435) doesn't match the actual (11434), Ollama would be reported unavailable.
- Cloud providers: available only if their API key env var is set (`get_api_key()` checks `os.environ`). `.env` contents were not inspected (safety rule). Whether keys exist is unknown (boolean only).

### 7.3 Provider selected by router

`ModelRouter.route()` (router.py lines 152-166): calls `eligible(request)` which filters by circuit breaker, availability, and local_only/allow_remote, then scores by (preference, specialist, priority, locality). Returns `candidates[0]` — the best-scored provider.

`ModelRouter.complete()` (lines 180-242): tries up to `max_attempts=3` candidates, with per-provider retries (exponential backoff) on transient failures. Returns `(reply, provider)` — **the caller can know which provider answered**.

`ModelRouter.stream()` (lines 323-403): tries candidates in order; on first failure, falls over to next. **Partial output from a failed provider is lost** — no recovery mid-stream.

### 7.4 Can auto select cloud before local?

**Yes.** With `provider = "auto"` and cloud priorities (0) vs Ollama (10), if a cloud provider has a key and is available, it is selected before Ollama. The `local` tie-break (-1 for local, 0 for remote) only matters when all other score fields tie — and priority (0 vs 10) already decided in favor of cloud. So `auto` can and does select a cloud provider before local when a cloud key is configured.

### 7.5 Provider used for actual request

Cannot be verified live — no desktop process running. Source evidence:
- `Orchestrator.run()` (orchestrator.py lines 380-401): emits `MODEL_ROUTED` with `model=model.describe()` and `local=model.local`.
- `Orchestrator.run()` lines 446-470: calls `router.complete()` which returns `(reply, used)`, emits `MODEL_COMPLETED` with `model=used.describe()`.
- On failure: emits `MODEL_COMPLETION_FAILED` (lines 454-460) with `trace_id`, `session_id`, `agent`, `duration_ms` — **but does NOT include the attempted model** in the payload.

### 7.6 model.describe() and used.describe()

`ModelProvider.describe()` (interfaces/model.py line 81-82): `return f"{self.name}:{self.model}" if self.model else self.name`. Contains both provider name and model identifier. ✓

`Alan.describe()` (assistant.py lines 360-373): routes a `RoutingRequest()` and returns `router.route(RoutingRequest()).describe()`. Falls back to `router.providers[0].describe()` on error. ✓

### 7.7 Failed attempts recorded?

Yes — `router.attempts` list (router.py line 86) records every `Attempt(provider, model, ok, error, duration_ms)`. Also `ModelRouter.complete()` builds a `failed` list for the error message.

### 7.8 Retry attempts visible?

Yes — each retry is recorded as a separate `Attempt` entry with `ok=False`. But there is no event emitted per retry — only `MODEL_FAILED` per provider attempt (not per retry within a provider).

### 7.9 Failover exposes original and final provider?

Partially. `complete()` returns `(reply, used)` where `used` is the final provider. The `failed` list in the exception contains all tried providers. But individual events don't chain original→final. `MODEL_COMPLETED` only has the final `used.describe()`.

### 7.10 Can an operator reconstruct which provider handled a request?

Through `MODEL_COMPLETED` (has `model=used.describe()`) and `MODEL_ROUTED` (has `model=model.describe()` and `local`). Through `MODEL_COMPLETION_FAILED` — **no**, the attempted model is not in the payload.

### 7.11 Is model.completed emitted only after successful generation?

Yes — `MODEL_COMPLETED` (orchestrator.py line 463) is emitted after `router.complete()` returns successfully. `MODEL_FINISHED` is also emitted by the router's `_try_provider` on success (router.py line 284).

### 7.12 Is the selected provider visible in runtime status?

Yes — `AlanRuntime.status()` (runtime.py lines 153-157) lists all providers with `{"provider": p.name, "model": p.model, "local": p.local, "available": p.available()[0]}`. But this shows **registered/available** providers, not the one used for the last request.

### 7.13 Is provider identity exposed to the desktop?

`/api/model` endpoint (neon_server.py lines 132-149) returns `alan.describe()` plus runtime models status. `/api/providers` returns provider key presence. The desktop UI could display this, but no desktop model-event subscriber was identified (per mission brief).

### 7.14 Can a user see the actual provider/model used for a response?

Through `/api/model` (returns `alan.describe()` which is the router's best choice, not the last-used) and through event history (if tracing enabled). The desktop does not subscribe to `model.*` events and does not display per-response provider info.

### 7.15 Port mismatch concern

settings.toml `[ollama] base_url = "http://127.0.0.1:11435"` but Ollama is actually listening on port 11434 (observed). The `OllamaProvider.available()` probes port 11435. This could cause Ollama to be incorrectly reported as unavailable, silently pushing all traffic to cloud providers.

---

## 8. EVENT BUS AND OBSERVABILITY FINDINGS

### 8.1 EventBus implementation (events.py)

- Thread-safe publish/subscribe with wildcard pattern matching (`tool.*`, `memory.*`, etc.)
- In-memory history buffer: `deque(maxlen=2000)` — oldest events evicted when full
- `emit()` records event to history, then notifies subscribers outside the lock
- Subscriber exceptions are caught with `except: continue` — **one failing subscriber never breaks others or the caller**
- `history()` supports filtering by `trace_id` and `names`
- `trace(trace_id)` returns all events with that trace ID
- `JsonlTrace` attaches as a `*` subscriber, appending each event to a JSONL file

### 8.2 Which components subscribe to model.* events?

Source search found NO desktop subscriber to `model.*` events. The router emits `MODEL_STARTED`, `MODEL_FINISHED`, `MODEL_FAILED` on the bus, and the orchestrator emits `MODEL_ROUTED`, `MODEL_COMPLETED`, `MODEL_COMPLETION_FAILED`. No component in the desktop path subscribes to these.

The desktop subscribes only to:
- `task.finished` → `on_finished` (shows tray notification)
- `task.failed` → `on_finished` (shows tray notification)

Both wrapped in `try/except: pass` (window_neon.py lines 72-93).

### 8.3 Are model events only held in memory?

Yes — by default. `JsonlTrace` persistence requires `attach_trace=True`, which only the CLI uses. The desktop does not enable it.

### 8.4 Can the desktop retrieve event history?

`AlanRuntime.trace(trace_id)` exists (runtime.py line 120) and returns `bus.trace(trace_id)`. But the desktop never exposes this through any API endpoint (`/api/model`, `/api/status` don't include event history) and doesn't subscribe to model events.

### 8.5 Are events correlated by trace_id?

Yes — `Event.trace_id` field and `EventBus.trace(trace_id)` filter. Orchestrator generates `trace_id = new_trace()` for each request and passes it through all events.

### 8.6 Can concurrent requests mix diagnostic records?

Each request gets its own `trace_id`. Events from concurrent requests share the same in-memory history buffer but are distinguishable by `trace_id`. However, with only 2,000-event buffer, high concurrency could evict older events.

### 8.7 Are event fields sufficient?

`MODEL_ROUTED`: model, duration_ms, local — sufficient to identify routing decision.
`MODEL_COMPLETED`: model, duration_ms — sufficient to identify final provider.
`MODEL_COMPLETION_FAILED`: trace_id, session_id, agent, duration_ms — **missing: attempted model, error reason is redacted but present**. Cannot tell which provider failed.

### 8.8 Can observer exceptions hide diagnostic failures?

Yes — `EventBus.emit()` catches all subscriber exceptions with `except: continue`. A failing observer silently drops events.

### 8.9 Does the event bus retain events after a request finishes?

Yes — events remain in the in-memory history (up to 2,000) until evicted by newer events or process exit. With `JsonlTrace`, they persist to disk.

### 8.10 Does the desktop expose any useful event history?

No — no endpoint returns event history, no UI subscribes to model events.

### 8.11 Recommended minimum observability (not implemented)

1. Enable `attach_trace=True` for desktop `build_runtime()` to persist events to `events.jsonl`.
2. Add `/api/events` endpoint to query recent event history by trace_id.
3. Include attempted model in `MODEL_COMPLETION_FAILED` payload.
4. Desktop subscriber to `model.*` events to display provider/model per response.
5. Log HTTP access (replace `log_message` pass-through).

---

## 9. RETRY, STREAMING FAILOVER, AND CIRCUIT BREAKER AUDIT

### 9.1 Implementation (router.py)

**Circuit breaker:** `_consecutive_failures` dict per provider name. `circuit_breaker_threshold = 3` (default). Providers with `>= threshold` consecutive failures are skipped in `eligible()`. Reset to 0 on success.

**Retry:** `max_attempts = 3` (default), `retry_delay = 1.0` (doubles each retry). Within `_try_provider()`, each provider is tried up to `max_attempts` times. Only transient errors retried (`_is_retryable()` checks connect timeout, read timeout, connection reset/refused).

**Streaming failover:** `stream()` tries candidates in order; on exception, falls to next. No mid-stream recovery.

### 9.2 Retry audit

| Check | Result | Evidence |
|-------|--------|----------|
| Only transient errors retried | PASS | `_is_retryable()` checks connect/read timeout markers |
| Correct retry limit | PASS | `max(1, self.max_attempts)` bounds attempts |
| Exponential backoff | PASS | `delay *= 2.0` after each retry |
| Maximum delay bounded | PASS (implicitly) | Bounded by `max_attempts` retries |
| Non-transient errors fail immediately | PASS | `break` on non-retryable exception |
| Timeout handling | PASS | Connect/read timeouts are retryable |
| No duplicate requests | PASS | Each attempt is a fresh `provider.chat()` call |

### 9.3 Streaming failover audit

| Check | Result | Evidence |
|-------|--------|----------|
| Failure before first token | Falls to next provider | `stream()` catches exception, tries next candidate |
| Failure after partial output | Partial output LOST | Docstring: "If a provider fails mid-stream, the remaining chunks are lost" |
| Partial output duplicated | Cannot happen on failover | Fallover only happens on exception before completion |
| Incomplete response marked successful | PASS | Only successful completion yields chunks; exception raises `NoModelAvailable` |
| Final provider reported correctly | PASS | `stream()` returns after successful provider; no return value needed (generator) |

**Gap:** No retry within a provider for streaming — `stream()` does not have the retry loop that `complete()` has. It tries each provider once.

### 9.4 Circuit breaker audit

| Check | Result | Evidence |
|-------|--------|----------|
| Failures tracked per provider | PASS | `_consecutive_failures[provider.name]` |
| Thread-safe | UNVERIFIED | No lock around `_consecutive_failures` read/write; `eligible()` reads it without lock |
| Cooldown expires correctly | PARTIAL | No explicit cooldown time — provider is skipped until a successful call resets count. No time-based recovery. |
| Concurrent request race | RISK | No lock on `_consecutive_failures`; concurrent requests could race on read/increment |
| Recovered provider unblocked | PASS | Success resets count to 0 (`complete()` line 230, `stream()` line 376) |
| Healthy provider incorrectly skipped | RISK | If `available()` returns false (e.g., port mismatch), provider is skipped before circuit breaker even applies |
| Breaker transitions observable | PARTIAL | No event emitted when breaker trips or recovers |

### 9.5 Test coverage

Existing tests in `tests/test_core.py` `TestModelRouter`:
- `test_local_is_preferred_over_cloud` — routing priority
- `test_local_only_never_reaches_a_cloud_model` — local_only filter
- `test_local_only_with_no_local_model_fails_loudly` — NoModelAvailable
- `test_operator_can_allow_cloud_for_private_requests` — local_only=False
- `test_remote_used_when_local_is_missing_the_capability` — category routing
- `test_category_routing_selects_a_specialist` — category routing
- `test_fallback_is_bounded` — max_attempts bounds fallback (3 attempts)
- `test_all_failing_gives_a_clear_error` — NoModelAvailable message
- `test_transient_failure_is_retried_with_backoff` — retry with TimeoutError
- `test_circuit_breaker_skips_broken_provider` — threshold skip
- `test_streaming_failover` — failover on streaming failure
- `test_empty_router_explains_itself` — empty router error

**Untested edge cases:**
- Circuit breaker time-based recovery (no cooldown exists)
- Thread safety of `_consecutive_failures` under concurrent requests
- Streaming retry within a provider (no retry loop in `stream()`)
- `MODEL_COMPLETION_FAILED` missing attempted model
- Port mismatch (Ollama on 11434 vs settings 11435) causing false unavailability
- Circuit breaker trip/recovery events not emitted

### 9.6 Features verified vs merely existing

Retry, circuit breaker, and streaming failover **exist as code** and have **unit tests** for the happy paths. However:
- Circuit breaker has no time-based cooldown (stays tripped until next success)
- No thread-safety lock on `_consecutive_failures`
- Streaming has no per-provider retry
- `MODEL_COMPLETION_FAILED` lacks attempted model

---

## 10. MEMORY SECURITY FINDINGS

### 10.1 MemoryAccessContext and user_id

`OrchestratorConfig.user_id` (orchestrator.py line 180): populated from `settings.memory.dataset` (default "alan"). Used in `MemoryAccessContext` for recall and writes.

`_recall()` (orchestrator.py lines 690-694): constructs `MemoryAccessContext(conversation_id=session_id, user_id=self.config.user_id, permitted_scopes={GLOBAL, PROJECT, TASK_PRIVATE})`.

Memory write contexts (orchestrator.py lines 1090-1135, 1201-1215): always include `user_id=self.config.user_id`.

### 10.2 Is configured user identity consistently propagated?

Yes — `self.config.user_id` is set in `OrchestratorConfig` from `settings.memory.dataset` and passed to every `MemoryAccessContext` used for recall and writes. No evidence of bypass.

### 10.3 Does missing user identity fail closed?

`user_id` defaults to `"alan"` (from `settings.memory.dataset`), never None in the desktop path. No code path checks for missing user_id and fails closed — it always has a value.

### 10.4 Is GLOBAL memory isolated by configured user_id?

Yes — `MemoryAccessContext` includes `user_id` in all GLOBAL-scope operations. The memory provider implementations (local_store, json_store, etc.) are responsible for enforcing this. Source review of `orchestrator.py` shows `user_id` is consistently included in contexts for GLOBAL scope writes (preferences) and recalls.

### 10.5 Administrative bypasses in preference code?

No administrative bypass found in preference update/deletion code. `_is_preference_removal()` (orchestrator.py ~1087) and `_is_historical_preference()` (~1114) both use contexts with `user_id` and `permitted_scopes={GLOBAL}`.

### 10.6 Do all memory providers enforce the same rules?

The routing is through `MemoryAccessContext` passed to provider methods. Provider implementations (local_store.py, json_store.py, mem0_provider.py, cognee_provider.py) were partially inspected. The `user_id` is passed consistently by the orchestrator. Whether each provider enforces it identically was not fully verified.

### 10.7 Can failed writes produce false success messages?

`_memory_decision()` (orchestrator.py ~1063): catches exceptions from `remember()`/`update()`/`forget()` with bare `except: pass` (lines 1109-1110, 1138-1139, 1228-1229). Failed writes are silently ignored. The `written` list only includes items that were successfully prepared, not necessarily persisted. A failed `remember()` does not add to `written`, so false success is limited — but a failed `update()` after setting `item.id = existing.id` could result in the item not being updated without clear reporting.

### 10.8 Cross-session recall

`auto_recall = true` (settings). Recall uses `session_id` as a ranking hint, not a filter (per source comment). GLOBAL-scoped items are accessible across sessions for the same `user_id`.

---

## 11. TEST EVIDENCE

Tests were discovered but **not executed** (read-only mission, no live external services required for most, but execution was avoided to remain strictly read-only and non-interfering).

### 11.1 Relevant test files

| Test file | Coverage | Executed? |
|-----------|----------|-----------|
| tests/test_core.py | EventBus, ModelRouter, Orchestrator, model routing, retry, circuit breaker, streaming failover | No |
| tests/test_models.py | Model download URL validation only | No |
| tests/test_desktop_speech.py | Desktop TTS integration (mocked SpeechOutput) | No |
| tests/test_desktop_neon_speech.py | Neon TTS enqueue (mocked) | No |
| tests/test_desktop_approvals.py | Desktop approval bridge over HTTP | No |
| tests/test_desktop_secrets.py | Desktop API key handling, provider setup | No |
| tests/test_tts.py | TTS sidecar | No |
| tests/test_memory.py | Memory isolation | No |
| tests/test_memory_local.py | Local memory store | No |
| tests/test_memory_access_isolation.py | Memory access isolation | No |
| tests/test_memory_concurrency.py | Memory concurrency | No |
| tests/test_neon_concurrency_phase1.py | Neon concurrency | No |
| tests/test_speech_output.py | SpeechOutput | No |

### 11.2 Test evidence summary (from source inspection, not execution)

**Router/retry/circuit breaker tests (test_core.py TestModelRouter):**
- `test_transient_failure_is_retried_with_backoff` — verifies TimeoutError retry
- `test_circuit_breaker_skips_broken_provider` — verifies threshold-based skip
- `test_streaming_failover` — verifies failover between providers
- `test_fallback_is_bounded` — verifies max_attempts bounds

**EventBus tests (test_core.py TestEvents):**
- `test_trace_id_correlates_a_request` — trace correlation
- `test_failing_subscriber_does_not_break_the_caller` — subscriber isolation
- `test_secrets_are_redacted_from_events` — secret redaction
- `test_successful_request_emits_a_full_trace` — full trace emission

**Desktop tests:**
- `test_desktop_neon_speech.py` — verifies `AlanNeonWindow()` creates `SpeechOutput`, `NeonHandler.speech_output` is set, /api/chat enqueues speech
- `test_desktop_speech.py` — same for non-neon desktop window
- `test_desktop_approvals.py` — approval bridge over HTTP
- `test_desktop_secrets.py` — API key handling, no key leakage to model

**Not covered by any test:**
- Desktop startup lifecycle (`run_desktop_neon.py`, `AlanNeonWindow.__init__`)
- HTTP server port binding (`start_server()`, port 8767)
- Process shutdown (`closeEvent()`, TTS sidecar termination)
- TTS sidecar lifecycle (orphan detection, cleanup)
- `init_alan()` exception handling
- `MODEL_COMPLETION_FAILED` missing attempted model
- Port mismatch (Ollama 11434 vs settings 11435)

### 11.3 Untested edge cases

1. `start_server()` port bind failure — no test
2. `init_alan()` swallowing `Alan()` construction errors — no test
3. TTS sidecar orphan after parent exit — no test
4. Desktop not subscribing to `model.*` events — no test
5. Circuit breaker thread safety — no test
6. Streaming per-provider retry — no test
7. `MODEL_COMPLETION_FAILED` without attempted model — no test
8. `events.jsonl` not populated by desktop (`attach_trace=False`) — no test

---

## 12. PRIORITIZED ISSUE REGISTER

| ID | Severity | Title | Direct Evidence | Root Cause | Confidence | User Impact | Fix Type |
|----|----------|-------|-----------------|------------|------------|-------------|----------|
| A-1 | CRITICAL | Desktop process not running; port 8767 not listening | Process snapshot: no `run_desktop_neon.py`; port scan: 8767 no listener | Startup failure during `init_alan()` or `start_server()`; no process running at all | High | Core application unavailable | Code/runtime |
| A-2 | HIGH | TTS sidecar orphaned after parent exit | PID 1888 running, parent PID 22680 gone; `CREATE_NEW_PROCESS_GROUP` used; `_stop_tts_sidecar()` only in `closeEvent()` | Sidecar detached; shutdown only on graceful close | High | Resource leak, orphan process | Code |
| A-3 | HIGH | `start_server()` has no try/except on port bind | `neon_server.py` lines 775-780 — bare `ThreadingHTTPServer` construction | Uncaught `OSError` on port conflict crashes window constructor | Medium | Desktop may exit silently on startup | Code |
| A-4 | HIGH | `init_alan()` swallows `Alan()` construction errors | `window_neon.py` lines 108-111 — `except Exception as e: print(...)`, continues with `self.alan=None` | Errors printed to console only, no disk log, app continues degraded | Medium | Silent degradation, no error visibility | Code |
| A-5 | HIGH | Persistent tracing disabled for desktop | `build_runtime(attach_trace=False)` default; desktop doesn't override; CLI uses `attach_trace=True` | Desktop constructs `Alan(confirmer=...)` → `build_runtime(settings)` with default | High | No crash diagnostics available after exit | Config/code |
| A-6 | MEDIUM | Ollama port mismatch: settings 11435, actual 11434 | settings.toml line 109: `base_url = "http://127.0.0.1:11435"`; observed listener on 11434 | Config points to wrong port; Ollama may be reported unavailable | Medium | Local model silently unavailable, traffic forced to cloud | Config |
| A-7 | MEDIUM | `MODEL_COMPLETED` missing attempted model | `orchestrator.py` lines 454-460 — `MODEL_COMPLETION_FAILED` lacks `model` field | Event payload not populated with attempted provider | Medium | Cannot reconstruct which provider failed on a request | Code |
| A-8 | MEDIUM | EventBus subscriber exceptions silently discarded | `events.py` lines 179-184 — `except: continue` | Observer failures never surface | Low | Diagnostic failures hidden | Code |
| A-9 | MEDIUM | Circuit breaker no time-based cooldown | `router.py` `_consecutive_failures` — skipped until next success, no time expiry | Provider stays tripped until a call succeeds | Low | Healthy provider may remain blocked | Code |
| A-10 | MEDIUM | Circuit breaker not thread-safe | `router.py` `_consecutive_failures` dict read/written without lock in `eligible()` | Concurrent requests race on failure count | Low | Incorrect skip decisions under concurrency | Code |
| A-11 | LOW | Streaming has no per-provider retry | `router.py` `stream()` — tries each provider once, no retry loop | Unlike `complete()`, no backoff within a provider | Low | Streaming fails over immediately on transient error | Code |
| A-12 | LOW | `NeonHandler.log_message` discards all HTTP logs | `neon_server.py` line 734-735 — `pass` | No access logging | Low | No HTTP request audit trail | Code |
| A-13 | INFORMATIONAL | `auto` selects cloud before local | settings.toml: cloud priority 0, ollama priority 10 | Intentional routing policy | Low | Cloud model answers when key present; expected behavior | None |
| A-14 | INFORMATIONAL | Two Python processes historically observed | Historical process tree: venv python and system python both running `run_desktop_neon.py` | No code evidence of self-spawning; origin undetermined | Low | Curiosity only, no current impact | None |

## 13. RECOMMENDED REMEDIATION ORDER

1. **Fix desktop startup reliability** (A-1, A-3, A-4): Add try/except around `start_server()` and `Alan()` construction in `init_alan()`; log errors to disk; ensure port bind failures are caught and reported.
2. **Enable persistent tracing for desktop** (A-5): Set `attach_trace=True` in desktop `build_runtime()` call so `events.jsonl` captures desktop sessions.
3. **Fix TTS sidecar lifecycle** (A-2): Ensure sidecar is terminated on all exit paths, not just `closeEvent()`; consider `atexit` handler or process group termination.
4. **Fix Ollama port mismatch** (A-6): Align settings.toml port 11435 with actual Ollama port 11434, or make the provider probe both ports.
5. **Add attempted model to `MODEL_COMPLETION_FAILED`** (A-7): Include `model` field in the failure event payload.
6. **Add circuit breaker thread-safety and cooldown** (A-9, A-10): Add lock around `_consecutive_failures`; add time-based recovery.
7. **Add per-provider retry to streaming** (A-11): Mirror `complete()`'s retry loop in `stream()`.
8. **Enable HTTP access logging** (A-12): Replace `log_message` pass-through with actual logging.

## 14. LIMITATIONS AND UNAVAILABLE LIVE TESTS

- Alan desktop was **not running** during investigation; no live process reproduction was possible.
- Port 8767 had no listener; `/api/status`, `/api/model`, `/api/tools` could not be queried.
- Live provider/model verification was **not performed** — no chat request was sent.
- `.env` file contents were not inspected (safety rule); whether API keys exist is unknown (boolean only).
- Existing tests were **not executed** (read-only mission); test results are from source inspection only.
- No memory database contents were read or inspected.
- Process tree could only be observed at a single point in time (two snapshots 10s apart were not performed as the process was not running).
- The second Python process from the historical observation could not be investigated live — no code evidence supports self-spawning.

## 15. FINAL READINESS VERDICT

**Alan is NOT ready for further live capability testing.**

The desktop application is not running, port 8767 is not listening, and the startup sequence has multiple silent-failure points (`start_server()` bind exceptions uncaught, `init_alan()` swallows construction errors, no persistent tracing for desktop sessions). An orphaned TTS sidecar confirms that process lifecycle management is broken.

Before live testing, the following should be addressed:
1. Desktop startup must be made reliable with error handling and logging.
2. Persistent event tracing must be enabled for desktop sessions.
3. TTS sidecar lifecycle must be tied to process lifetime.
4. The Ollama port mismatch must be resolved.

These are code/configuration changes outside the scope of this read-only diagnostic mission.

---

## CHANGES MADE

- Source files modified: NO.
- Configuration modified: NO.
- Environment files modified: NO.
- Processes terminated: NO.
- Processes restarted: NO.
- Dependencies installed or updated: NO.
- User data modified: NO.

The only new file created is this diagnostic report:
`C:\work\Alan\ALAN_MASTER_DIAGNOSTIC_REPORT.md`

No other project files were created, modified, or deleted. This was a strictly read-only forensic investigation.
