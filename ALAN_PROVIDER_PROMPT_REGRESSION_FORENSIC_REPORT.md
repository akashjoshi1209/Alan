# ALAN PROVIDER PROMPT REGRESSION FORENSIC REPORT

**Repository:** `C:\work\Alan`  
**Investigation date:** 2026-11-20  
**Report file:** `C:\work\Alan\ALAN_PROVIDER_PROMPT_REGRESSION_FORENSIC_REPORT.md`

---

## 1. EXECUTIVE SUMMARY

A provider-configuration prompt reappeared after the previous provider prompt isolation remediation. The user's exact request — "Use ONLY filesystem.list. List this directory: C:\work\Alan\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920... Do not use shell commands, VibeCoder, provider setup, or any other tool." — triggered the response:

> "Send the provider name and API key together in one message. Alan is free-models only: NVIDIA (nvapi-...), Groq (gsk_...), OpenRouter with a model id ending in :free, or local Ollama. A supported key is saved locally and never sent to the model."

This response originates from the `provider_setup_requested()` code path in `credentials.py`, which incorrectly classified the user's filesystem request as a provider configuration request.

---

## 2. PROMPT ORIGIN — EXACT FUNCTION

The exact response text is produced in **two locations**:

### 2.1 `src/alan/desktop/neon_server.py`, `_chat_response()` function (lines 80-88)

```python
if provider_setup_requested(text):
    return {
        "reply": (
            "Send the provider name and API key together in one message. "
            "Alan is free-models only: NVIDIA (nvapi-...), Groq (gsk_...), "
            "OpenRouter with a model id ending in :free, or local Ollama. "
            "A supported key is saved locally and never sent to the model."
        )
    }
```

### 2.2 `src/alan/desktop/window.py`, `AlanNeonWindow` message handler (lines 160-165)

```python
if provider_setup_requested(user):
    self.terminal.append_message(user, user=True)
    self.terminal.append_message(
        "Send the supported provider name and API key together in one message. Alan will save it locally without sending it to the model.",
        user=False,
    )
    self.terminal.set_enabled(True)
    return
```

Both call sites delegate the decision to **`provider_setup_requested()`** in `src/alan/desktop/credentials.py`.

---

## 3. ROOT CAUSE — `provider_setup_requested()` in `credentials.py`

### 3.1 The flawed logic (before fix)

```python
def provider_setup_requested(text: str) -> bool:
    explicit_actions = [
        r"\bset\s+up\b", r"\bconfigure\b", r"\badd\b", r"\bnew\b",
        r"\bset\b", r"\bchange\b", r"\bupdate\b", r"\bremove\b",
        r"\bdis(?:able|able)\b", r"\buse\b",
    ]
    has_explicit_action = any(
        re.search(pattern, text, re.I) for pattern in explicit_actions
    )
    if not has_explicit_action:
        return False

    config_target_patterns = [r"\b(?:api|key|provider|model)\b"]
    has_config_target = any(
        re.search(pattern, text, re.I) for pattern in config_target_patterns
    )
    return has_explicit_action and has_config_target
```

**Defect 1 — No negation detection:** The function checks for action words and config targets anywhere in the text, but does not check for negation words ("do not", "never", "don't", "no") preceding them. The user's request "Do not use provider setup" contains both "use" (action) and "provider" (config target), so it triggers.

**Defect 2 — No sentence scoping:** Action words and config targets are matched anywhere in the text, not within the same sentence. "Use ONLY filesystem.list" contains "use" in one clause, and a file path or directory name containing "provider" could appear elsewhere, causing a false positive.

**Defect 3 — Broad action word list:** `\buse\b` matches "Use" in "Use ONLY filesystem.list", which is not a configuration action at all.

### 3.2 Call path for the failing request

```
neon_server._chat_response(text)
  → provider_setup.maybe_handle(alan, text)     # returns None (no key, no intent)
    → provider_setup_requested(text)            # returns TRUE (BUG)
      → explicit_actions matches "use" in "Use ONLY..."
      → config_targets matches "provider" in "provider setup"
      → returns True
  → returns provider setup prompt JSON          # WRONG: should be filesystem.list
```

### 3.3 Directory name as false API key (separate but related defect)

The directory name `__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920` (40 characters) also matched `_KEY_PATTERNS[4]` (`\b[A-Za-z0-9_\-]{32,}\b`) in `provider_setup.py`'s `_find_key()` function, causing it to be treated as an API key. This was fixed in the previous remediation but is mentioned here for completeness.

---

## 4. RUNTIME IDENTITY / PROCESS PROVENANCE

### 4.1 Processes found during investigation

| PID | Process Name | Executable Path | Start Time | Role |
|-----|-------------|-----------------|------------|------|
| 6456 | python | `C:\Users\joshi\AppData\Local\Programs\Python\Python312\python.exe` | 20-11-26 10:59:52 | Old desktop instance (killed) |
| 7872 | python | `C:\Users\joshi\AppData\Local\Programs\Python\Python312\python.exe` | 20-11-26 ~11:20 | Current desktop instance (testing) |
| 4380 | python | `C:\work\Alan\env\browser\python\python.exe` | 19-11-26 | Browser sidecar |
| 6364 | python | `C:\work\Alan\env\tts\python\python.exe` | 19-11-26 | TTS sidecar |

### 4.2 Port ownership

Port 8767 was listened on by PID 7872 during live testing. All other connections to port 8767 were in TIME_WAIT state from previous connections.

### 4.3 Source code verification

The running server loads `src/alan/desktop/credentials.py` from `C:\work\Alan\src\alan\desktop\credentials.py` (verified by adding runtime identity diagnostics to `/api/diagnostics`). The SHA-256 hash of the credentials module source is `c91b4277cc84f897` (after the fix).

---

## 5. ALL PROMPT SOURCES SEARCHED

Searched for all distinctive fragments of the provider setup response:

| Fragment | Locations |
|----------|-----------|
| "Send the provider name and API key together in one message" | `neon_server.py:83`, `window.py:163` |
| "Alan is free-models only" | `neon_server.py:84` |
| "A supported key is saved locally and never sent to the model" | `neon_server.py:86` |
| "I could not identify the provider from that key" | `provider_setup.py:723` |

The only code paths that produce provider-configuration responses are:
1. `provider_setup.maybe_handle()` → `_finish()` → provider setup error messages (in `provider_setup.py`)
2. `provider_setup_requested()` → `neon_server._chat_response()` → generic setup prompt (in `neon_server.py`)
3. `provider_setup_requested()` → `AlanNeonWindow` message handler → generic setup prompt (in `window.py`)

No other code paths generate provider setup prompts. The fix to `provider_setup_requested()` in `credentials.py` covers all three call sites since they all delegate to this function.

---

## 6. EVIDENCE SUMMARY

| Evidence | Value |
|----------|-------|
| Prompt source function | `provider_setup_requested()` in `credentials.py` |
| Triggering condition | `\buse\b` matches "Use" + `\bprovider\b` matches "provider" |
| Negation detection before fix | None — "Do not use provider setup" triggered setup |
| Sentence scoping before fix | None — action and target could be in different sentences |
| Runtime identity | PID 7872, system Python, `C:\work\Alan\src` |
| Source hash | `c91b4277cc84f897` (after fix) |

---

## 7. CONCLUSION

The regression is caused by `provider_setup_requested()` in `credentials.py` lacking:
1. **Negation detection** — "do not use provider setup" is not recognized as a negation
2. **Sentence scoping** — action words and config targets are matched globally, not per-sentence

The fix adds both. No other code paths need changes since all provider setup prompts route through this function.
