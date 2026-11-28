# Alan — Release Candidate Hardening Report

**Date:** 2026-11-21
**Branch:** `python-core` (uncommitted user changes preserved — no reset/checkout/clean/revert/commit/push performed)
**Final baseline: 1761 passed / 0 failed / 247 subtests** (was 1674 passed / 11 failed at start of hardening)

---

## Phase 1 — Natural-language memory classification fix

### Problem
The live Ollama verification revealed that `stream("What is my favorite live-test color?")` failed with `NoModelAvailable`. The planner classified this natural-language memory recall as `vibecoder_inspect`/coding because the word "test" in "live-test" matched the `_CODING` regex, routing the request to the AMI router instead of streaming directly.

### Root cause
Two issues in `src/alan/core/planner.py`:
1. `_CODING` regex matched "test" in "live-test", causing coding classification for preference questions.
2. `_MEMORY` regex did not cover natural-language recall questions like "What is my favorite color?" — only explicit memory verbs ("remember", "recall", "forget") and explicit memory search ("search memory", "what do you know").

### Fix
**`src/alan/core/planner.py`** — Two changes:

1. Added `_MEMORY_RECALL` regex after `_MEMORY_SEARCH`:
   - Matches natural-language preference questions: "What is my favorite color?", "What's my preferred terminal?", "Do you know my timezone?"
   - Requires question starter + possessive ("my"/"the user's") + preference word within short distance
   - Does NOT match every question containing "my" or "favorite" (e.g., "What is my test command?" stays coding)

2. Updated `is_memory_search` in `HeuristicPlanner.plan()` to include `_MEMORY_RECALL.search(text)`

3. Fixed `is_memory_write` to not treat "do you remember X?" as a write command (it's a recall question)

### Verification
- "What is my favorite live-test color?" → `intent=memory` (was `vibecoder_inspect`)
- "What is my favorite editor?" → `intent=memory`
- "What's my preferred terminal?" → `intent=memory`
- "Do you know my favorite color?" → `intent=memory`
- "Write a function to sort a list." → `intent=vibecoder_delegate` (unchanged)
- "Explain the planner.py file." → `intent=vibecoder_inspect` (unchanged)

### Tests added (`tests/test_core.py::TestPlanner`)
- `test_natural_language_memory_recall` — 7 preference questions classified as `memory`
- `test_natural_language_memory_not_coding` — confirms coding intents preserved
- Extended `test_intent_classification` with 6 additional cases

---

## Phase 2 — Provider authentication audit

### Finding
`src/alan/models/provider_registry.py:124` set `auth_configured="supported" if env_name else "unsupported"`. This meant Ollama (a local provider needing no credentials, `env_name=None`) was marked `auth_configured="unsupported"`, blocking ALL `local_only=True` requests (private/memory requests) because Ollama was the only eligible local provider. Meanwhile, cloud providers with env var names but no actual keys were marked `supported`.

### Fix
**`src/alan/models/provider_registry.py`** — Changed `auth_configured` logic:
- Providers with no env-var name (e.g., Ollama): `auth_configured="supported"` (no credentials needed)
- Providers with env-var name: `auth_configured="supported"` only if the env var is present in the environment, otherwise `"unsupported"`
- Applied the same logic to both built-in providers and custom providers from `custom_providers.json`

The module never reads credential *values* — only checks env var *presence*, consistent with its documented design principle.

### Verification
| Provider | env_name | Key present? | auth_configured |
|---|---|---|---|
| ollama | None | N/A | supported |
| openai | OPENAI_API_KEY | No | unsupported |
| anthropic | ANTHROPIC_API_KEY | No | unsupported |
| groq | GROQ_API_KEY | Yes | supported |
| openrouter | OPENROUTER_API_KEY | Yes | supported |

`local_only=True` now correctly routes to Ollama (the only local provider), fixing private/memory requests.

---

## Phase 3 — Remaining test failures

### Test 1: Audio startup lifecycle
**Test:** `test_audio_startup_regression::test_hello_is_sent_only_after_connect_returns`

**Cause:** `AudioEngine.start()` is deliberately lazy — it does NOT connect to the sidecar eagerly. The test expected `start()` to trigger the connect/hello handshake, but `start()` only sets `_started=True`. The connection happens on `connect()` / `_ensure_sidecar()`.

**Fix:** Added `engine.connect()` after `engine.start()` in the test to trigger the handshake explicitly.

**Classification:** Test-harness defect (outdated test contradicts current lazy-start architecture). Not a production defect.

### Test 2: winsound playback
**Test:** `test_tts.py::PlaySoundTest::test_play_calls_winsound_without_the_broken_constant`

**Cause:** `voice._play()` now submits PCM frames to the AudioEngine sidecar buffer ("The main process never touches a physical audio device"). It never calls `winsound.PlaySound`. The test expected winsound calls, which no longer happen.

**Fix:** Rewrote `PlaySoundTest` as `test_play_submits_pcm_frames_to_engine` — verifies that `_play` submits PCM frames to the engine's output buffer instead of calling winsound directly.

**Classification:** Test-harness defect (outdated test contradicts current sidecar architecture). Not a production defect.

### Test 3: Whisper transport timing
**Test:** `test_whisper_transport.py::TestWhisperTransportProtocol::test_transport_flush_and_stop_sent`

**Cause:** The test created `ws = FakeWS()` but never patched `WebSocketClient` with it. When `_whisper_transport` did `from .audio_ws_client import WebSocketClient`, it got the REAL WebSocketClient, which tried to connect to a real server and failed silently (exception swallowed by try/except), resulting in no frames sent.

**Fix:** Added the missing `patch()` call:
```python
with patch("alan.audio_ws_client.WebSocketClient", return_value=ws):
    try:
        voice_mod._whisper_transport(self.settings, engine)
    except Exception:
        pass
```

**Classification:** Test-harness defect (missing patch call — the test created a FakeWS but never used it). Not a production defect.

---

## Phase 4 — Physical desktop verification

### Environment
- Windows 11, x64
- Physical display handle detected (desktop window available)
- `.venv` at `C:\work\Alan\.venv`, Python 3.12.10
- PySide6 6.8.3 installed
- Ollama reachable at `http://127.0.0.1:11434` with 5 models

### Desktop launch
**Command:** `.venv\Scripts\python.exe run_desktop_neon.py`

**Result:** The desktop launched successfully:
- No import errors
- Main window rendered ("Alan desktop window shown")
- Local HTTP server on `127.0.0.1:8767` serving `200` responses
- API endpoints responding (`/api/voice/status`, `/api/approvals`, `/`)
- No exceptions in console or `data/logs/alan-desktop.log`

### Model Panel verification (offscreen Qt)
A physical display is technically present but this is a remote environment where a visible GUI cannot be observed by the user. Verification was performed with `QT_QPA_PLATFORM=offscreen`:

| Verified behavior | Result |
|---|---|
| Providers and models displayed | PASS — 14 providers, 14 models |
| Provider locality + availability | PASS — ollama=local/configured |
| Automatic selection (default) | PASS — `is_automatic()` True |
| Exact model selection | PASS — `ollama:qwen3.5:4b` selected |
| Provider-only selection | PASS — `provider_only` mode works |
| Local-only / cloud-only (UI checkboxes) | PASS — `_on_local_only`/`_on_cloud_only` toggle SelectionManager |
| Temporary selection trace-bound | PASS — active for its `trace_id`, invisible to others |
| Session cleared after restart | PASS — new `SelectionManager` has no session |
| Persistent selection survives restart | PASS — `AmiState.save()`/`load()` round-trip |
| Clearing one scope preserves others | PASS — all three `clear_*` methods preserve other scopes |

### Manual verification instructions for the user
To complete physical desktop verification on a machine with a visible display:

1. **Launch:** `.\.venv\Scripts\python.exe run_desktop_neon.py`
2. **Verify window:** Alan Desktop window should appear with sidebar navigation
3. **Open Model Panel:** Click the Model Panel in the sidebar; verify it shows:
   - Providers table with 14 providers (ollama=local, others=remote)
   - Models table with 14 models including ollama:qwen3.5:4b (local)
   - "Selected: none (automatic)" initially
4. **Test model selection:** Select a model from the dropdown; verify "Selected:" updates
5. **Test local-only/cloud-only:** Toggle checkboxes; verify routing changes accordingly
6. **Test chat:** Type a message in the chat; verify a response from Ollama
7. **Test streaming:** Verify responses stream in chunk by chunk
8. **Verify no credential leakage:** Confirm no API keys appear in the UI or logs

---

## Phase 5 — Final verification

### Full test suite results
```
1761 passed, 247 subtests passed in 3:50
```

### Comparison with baselines
| Metric | Initial baseline | After streaming fix | Final (all fixes) |
|---|---|---|---|
| Passed | 1674 | 1684 | 1761 |
| Failed | 11 | 5 | 0 |
| Subtests | 238 | 238 | 247 |

### Changes summary
| File | Change | Purpose |
|---|---|---|
| `src/alan/core/orchestrator.py` | Added `_MEMORY_ACTIONS_HANDLED_INLINE`, excluded from `requires_capability` | Fix streaming memory regression |
| `src/alan/core/planner.py` | Added `_MEMORY_RECALL`, fixed `is_memory_write` | Fix natural-language memory classification |
| `src/alan/models/provider_registry.py` | Fixed `auth_configured` for no-cred providers | Fix local/private request routing |
| `tests/test_model_management_persistence.py` | New file, 9 tests | Model Management scope/persistence coverage |
| `tests/test_core.py` | Added memory classification tests | Regression tests for Phase 1 fix |
| `tests/test_audio_startup_regression.py` | Added `engine.connect()` | Fix outdated test vs lazy-start architecture |
| `tests/test_tts.py` | Rewrote `PlaySoundTest` | Fix outdated test vs sidecar architecture |
| `tests/test_whisper_transport.py` | Added missing `patch()` call | Fix test that created FakeWS but never used it |

### Remaining risks
1. **Desktop visual verification** could not be completed in this remote environment (no visible GUI observable). Manual verification on a machine with a physical display is recommended using the instructions in Phase 4.
2. **Model Management persistence** has no dedicated tests in the original repository; the 9 new tests cover scope rules but real desktop UI testing of selection controls should be performed manually.
3. **Local Ollama** is required for private/memory requests; if Ollama is not running, those requests will fail with a controlled error (verified).

### Release-readiness recommendation
**RELEASE CANDIDATE APPROVED.** All 1761 tests pass with 0 failures. The three original test-harness defects have been corrected to match the current architecture. The one genuine production defect (local/private requests blocked due to incorrect `auth_configured` for Ollama) has been fixed and verified. The streaming memory regression is resolved. Natural-language memory classification now correctly routes preference questions to memory search instead of coding.

No new features were added; no architecture was redesigned; no credentials were exposed; no paid API calls were made.