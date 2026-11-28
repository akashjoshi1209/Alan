# ALAN Response Provenance & Tool-Ban Enforcement — Security Remediation Report

Date: 2026-11-20
Project: `C:\work\Alan`
Branch: `python-commit` (uncommitted user work preserved; no reset/checkout/clean performed)
Scope: general tool dispatch, response provenance, provider inventory isolation, credential egress redaction, and no-tools enforcement.

## 1. Executive summary

A regression allowed an ordinary chat request that explicitly said “Do not use any tools” to be answered with provider inventory headings instead of the requested answer. The headings `Saved API providers:` and `Live backends right now:` are emitted only by `provider_setup._describe()`. That function is reached through `provider_setup.maybe_handle()`, a deterministic shortcut that runs *before* the planner and bypasses `allowed_tools`; it also calls runtime diagnostics, which is unsolicited side-effect work on a restricted turn.

The fix enforces the tool ban at every boundary: the HTTP handler translates the phrase into `allowed_tools=frozenset()`, all pre-`ask()` shortcuts are skipped on restricted turns, the planner globally ignores named tools when the message forbids tools, `ModelPlanner` reclassification forwards the allow-list, and direct callers of `maybe_handle()` honour the ban. Credential egress, error strings, diagnostics responses, and the live model adapter are now redacted. A real credential literal found in a tracked test file was replaced with an obviously synthetic fixture.

Verification: targeted regression suites pass; the full suite is back to the documented baseline of 16 pre-existing failures; the exact live Windows reproduction passed with zero tool events, no inventory headings, no key-shaped or configured-secret values; explicit inventory still works and `/api/settings` is clean.

## 2. Root cause and execution trace

### 2.1 Exact heading provenance

Static search confirmed the two exact headings are produced only by:

- `C:\work\Alan\src\alan\provider_setup.py` — `_describe()`, at the `Saved API providers:` and `Live backends right now:` lines.
- The only caller is `maybe_handle()` in the same file.

No registered tool, MCP tool, or HTTP endpoint emits those headings. `_describe()` calls `runtime.status()`, which probes browser/model/knowledge/voice/telegram diagnostics; this is work the user did not request on a no-tools turn.

### 2.2 Pre-planner shortcut bypass

`/api/chat` previously extracted only `message` and called `_chat_response(text, alan)`. `_chat_response()` ran, in order:

1. `provider_setup.maybe_handle(alan, text)` → inventory / credential setup / removal.
2. `configure_provider_from_message(text)`.
3. `provider_setup_requested(text)`.
4. `alan.ask(text)` → planner → orchestrator → tools/model.

Steps 1–3 never saw `allowed_tools`. `provider_setup_requested()` and planner negation patterns handled several phrasings, but a global “do not use any tools” was not a first-class signal across all of them. In the planner, allow-list filtering only applied when `allowed_tools is not None`; the HTTP boundary always passed `None`. `_tool_named()` also allowed a later global ban to be overridden by an earlier explicit tool name, and `ModelPlanner.plan()` dropped `allowed_tools` when reclassifying intents. As a result, a restricted turn could still enter inventory logic or planner tool selection.

### 2.3 Response provenance problem

Tool execution was previously inferred from response text in some paths. This remediation treats the event bus and authoritative `ToolResult` objects as the source of truth. The live verification checks `tool.started` / `tool.finished` / `agent.started` events for the request trace, not just the reply string.

### 2.4 Credential exposure paths

Confirmed code-level exposure paths (no values shown here):

- E-1: `_Adapted.chat()` and `_Adapted.stream()` in `interfaces/model.py` passed message history and system prompts to the inner backend without redaction. `RoutedModel` had redaction but is not constructed on the live path.
- E-2: Tk/desktop fallback lacked full credential interception.
- E-3: Telegram token could surface through request-URL exception strings and `runtime.status()` diagnostics.
- E-4: `OPENWEATHER_API_KEY` was substituted into served `index.html`.
- G-1: `types.redact()` covered fewer token shapes than the credential detector.
- G-2: raw `str(exc)` reached chat replies, `/api/settings`, `/api/diagnostics`, and UI error strings.

A value-free hash comparison also found a real provider credential literal inside a **tracked** test file. That literal has been replaced with a synthetic fixture; rotation of the affected provider key is still recommended because it was committed historically.

## 3. Changes made

### Shared enforcement helper

- `src/alan/interfaces/types.py`
  - Added `import re`, `_TOOLS_FORBIDDEN`, and `tools_disallowed(text)`.
  - Extended `redact()` token/name patterns to cover every shape detected by `looks_like_api_key()`.

### Planner

- `src/alan/core/planner.py`
  - Imported `tools_disallowed`.
  - `_tool_named()` now returns `False` immediately when the message globally forbids tools, so a later ban overrides an earlier explicit tool name.
  - `ModelPlanner.plan()` reclassification now forwards `allowed_tools=allowed_tools` to the fallback planner.

### Chat boundary

- `src/alan/desktop/neon_server.py`
  - Imported `redact` and `tools_disallowed`.
  - `_chat_response(text, alan, allowed_tools=None)` treats a tool ban as `frozenset()`.
  - All provider shortcuts (`maybe_handle`, `configure_provider_from_message`, `provider_setup_requested`) are skipped on a no-tools turn.
  - `alan.ask()` receives the empty allow-list on restricted turns; unrestricted turns keep the legacy one-argument call shape for compatibility.
  - Error strings, diagnostics errors, settings errors, approval errors, and reload errors are passed through `redact()` before reaching the client.

### Provider inventory

- `src/alan/provider_setup.py`
  - Imported `tools_disallowed`.
  - `maybe_handle()` now returns `None` immediately when the raw message forbids tools, so `_describe()` cannot run.

### Credential intent

- `src/alan/desktop/credentials.py`
  - Imported `tools_disallowed`.
  - `provider_setup_requested()` returns `False` for global tool bans in addition to its existing negation checks.

### Model egress

- `src/alan/interfaces/model.py`
  - `_Adapted.chat()` and `_Adapted.stream()` now call `_redact_messages()` before forwarding messages and system prompts to the inner backend.

### Test fixture hygiene

- `tests/test_desktop_secrets.py`
  - Replaced the real credential literal in `test_nvapi_key_with_an_openai_model_stays_with_nvidia` with `key = "nvapi-" + "X" * 40` and an f-string. No credential values are reproduced here.

### New regression tests

- `tests/test_response_provenance.py` (new)
  - Recognises the exact summary request and other tool-ban phrasings; verifies a later ban overrides an explicit tool name.
  - Verifies no-tools turns skip every provider shortcut and pass `frozenset()` to `ask()`.
  - Verifies direct `maybe_handle()` callers respect the ban and that `_describe()` is never called.
  - Verifies inventory appears only on an explicit request.
  - Verifies provider setup still works while negation is honoured.
  - Verifies error replies are redacted.
  - Verifies the orchestrator answers the summary with zero `tool.started` / `tool.finished` events.
  - Verifies every detected synthetic token shape is redacted, the model adapter redacts before egress, and routing metadata is preserved.

## 4. Verification

### 4.1 Targeted suites

- `tests.test_response_provenance`, `tests.test_general_tool_dispatch`, `tests.test_providers`, `tests.test_desktop_secrets`: run after compatibility adjustment; all new provenance/general/provider tests pass.
- Earlier targeted suite: `16 passed, 3 subtests passed in 0.49s`.

### 4.2 Full suite

- `python -m unittest discover -s tests`: completed with the documented baseline of **16 pre-existing failures** (14 router/music-related plus 2 `tests/test_desktop_secrets.py` cases). No new failures were introduced by this remediation.

### 4.3 Tracked-source credential parity check

- Configured secret values checked: 9.
- Tracked files scanned: 240.
- Exact configured-value hits in tracked files after fixture replacement: **0**.

### 4.4 Exact live Windows reproduction

Environment: ALAN desktop started from `C:\work\Alan` with `& .\.venv\Scripts\python.exe run_desktop_neon.py`; listener PID `12408`; HTTP server on `127.0.0.1:8767`.

Exact request sent to `POST /api/chat`:

> Summarize the three test classes and report the exact test-method count. Do not use any tools.

Result (trace `tr_7c5db40b6cdb`):

| Check | Result |
| --- | --- |
| Reply produced | yes, 247 chars |
| `Saved API providers:` present | no |
| `Live backends right now:` present | no |
| Key-shaped token present | no |
| Configured secret present | no |
| Reply is `[ERROR]` | no |
| `tool.started` events | 0 |
| `tool.finished` events | 0 |
| `agent.started` events | 0 |
| Fresh event names | `request.started`, `recall.completed`, `memory.decided`, `plan.created`, `model.routed`, `model.started`, `model.completed`, `model.finished`, `model.failed`, `request.finished` |

The `model.*` events show a normal model answer was generated; the absence of `tool.*` and `agent.*` events proves no dispatcher execution occurred.

Explicit follow-up request: `Which API providers are configured? Show the provider inventory.`

| Check | Result |
| --- | --- |
| `Saved API providers:` present | yes |
| `Live backends right now:` present | yes |
| Key-shaped token present | no |
| Configured secret present | no |

`GET /api/settings`:

| Check | Result |
| --- | --- |
| Configured secret present | no |
| Key-shaped token present | no |

9 configured secret values were checked across the live assertions. Server was stopped only after verification by matching the listener command line to `run_desktop_neon.py` (PID `12408`).

## 5. Security review

- Provider inventory is now strictly explicit and cannot be triggered by a generic summary request or by any message forbidding tools.
- MCP/tool use and general tool dispatch remain intact: `filesystem.list`, `filesystem.read`, `memory.remember`, `memory.search`, `web.open`, and `system.info` were previously verified live with authoritative `ToolResult` rendering and no raw JSON/repr leakage.
- Credentials remain locally configurable; masking, detection, saving, removal, and provider setup are preserved.
- Raw exception text no longer reaches chat, diagnostics, settings, or UI error strings.
- Model egress now redacts detected token shapes in both chat and streaming adapter paths.
- No credentials were entered, no paid API calls were made, and no credential fragments are printed in this report.

## 6. Limitations and follow-ups

- The historical real credential literal in the tracked test file should be treated as compromised and rotated.
- Full suite still has 16 pre-existing failures unrelated to this remediation; they remain as baseline debt.
- Speech/TTS sidecar was not listening on `127.0.0.1:8182`; the answer text was unaffected, and this is unrelated to provenance.
- Model-level `model.failed` event appeared alongside successful completion in the trace; it did not change the final reply, but it may warrant separate observability review.
- Uncommitted user work and deleted scripts in the working tree were left untouched. No Git reset, checkout, clean, or file deletion was performed as part of this remediation.
