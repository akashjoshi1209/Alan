# ALAN General Tool Dispatch — Remediation Report

**Date:** 2026-11-20  
**Project:** `C:\work\Alan`  
**Scope:** Planner → capability handler → tool registry → backend → result → orchestrator → user-facing reply  
**Status:** Verified in process, by regression tests, and live on Windows.

---

## 1. Objective

Fix ALAN’s general tool dispatch so an explicitly named registered tool actually runs, its real backend result reaches the user, and a model-generated tool-call JSON string is never treated as execution or as the answer.

The exact reproduction request remained the acceptance anchor:

```text
Use ONLY filesystem.list.

List this directory:
C:\work\Alan\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920

Return the actual result.

Do not create it.
Do not use provider setup, shell commands, or VibeCoder.
```

Before the fix this planned as `chat` / `answer`; the model produced raw JSON such as:

```json
{"tool": "filesystem.list", "path": "C:\\work\\Alan\\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920"}
```

That string was shown as the reply even though no tool had run.

---

## 2. Root cause

Two independent gaps combined:

1. **Planner gap** — `_FS_LIST_VERB` required a leading `list|show|ls|dir|read`. “Use ONLY filesystem.list.” began with `use`, and there was no parser for explicit namespaced tool names such as `filesystem.list`, `filesystem.read`, or `system.info`. The request therefore degraded to `chat`/`answer`.
2. **Result-delivery gap** — `router.complete()` had no tool plumbing. The model saw the tool name in the prompt and emitted tool-call JSON as prose. Nothing distinguished “the model wrote a tool call” from “the registry executed a tool,” so the raw argument object was returned as though it were a result.

A third, later-found rendering defect let Python `repr` lists and internal dict shapes leak into a few direct-result and memory-search replies. That is also fixed.

---

## 3. Deterministic capability handlers vs. model-generated tool calls

**Deterministic capability handler:** a planner action mapped through `_ACTION_TO_TOOL` and `_CAPABILITY_HANDLERS`, validated with the tool’s declared `input_schema`, and executed only by `ToolRegistry.invoke()`. Evidence is a `tool.started` plus `tool.finished`/`tool.failed` event for the same trace, and, in tests, a recorded `tool_results` entry.

**Model-generated tool call:** ordinary model output that happens to look like JSON or `to=tool(...)`. The model has no execution channel in this path. It is text, not evidence. The orchestrator now detects it with `_looks_like_raw_tool_call()` and replaces it with authoritative observations or an explicit refusal.

For explicit namespaced tool requests, the model is not consulted at all. The planner sets `Plan.direct_result=True`; `Orchestrator.run()` routes to `_run_direct_result()` before `router.complete()`. The regression test proves this by asserting `model.prompts == []` while the real backend is called once.

---

## 4. Execution path after the fix

```text
User request
  → HeuristicPlanner._explicit_tool_plan()
      recognizes filesystem.list / filesystem.read / memory.remember /
      memory.search / web.open / system.info when affirmative
      extracts path/url/query from the request
      sets Plan.direct_result=True
  → _filter_steps_for_tools()
      enforces allowed_tools and clears direct_result if blocked
  → Orchestrator.run()
      sees plan.direct_result and calls _run_direct_result()
  → _execute_step()
      resolves capability → registered tool
      filters arguments to the tool’s schema
      calls ToolRegistry.invoke() through permission gate
  → Real backend
      LocalExecution.list_dir/read_file, JsonMemory, web.open, System.info, ...
  → ToolResult
      ok / output / error / executed recorded
  → _render_direct_results()
      renders authoritative ToolResult output only
  → AgentResult.output → /api/chat reply
```

Failed tools stop that branch: no success text is synthesized, no unrelated tool is invoked, and the backend error is rendered. A missing directory is never created.

---

## 5. Production changes

### 5.1 Planner — `src/alan/core/planner.py`

- `Plan.direct_result` added and serialized (`planner.py:64`, `:74`).
- `system_info` mapped to `system.info` (`planner.py:102`).
- `_filter_steps_for_tools()` enforces `allowed_tools`, replaces blocked steps with `answer`, and clears `direct_result` when blocked (`planner.py:125–163`).
- `_fs_path()` skips namespaced tool-name tokens such as `filesystem.read`, so it no longer mistakes the tool name for a path (`planner.py:524`).
- `_EXPLICIT_TOOL_PATTERNS`, `_NEARBY_NEGATION`, `_tool_named()`, and `_explicit_tool_plan()` recognize affirmative, non-negated explicit tool requests (`planner.py:735–851`).
- Replanning preserves `direct_result` (`planner.py:1599`).

### 5.2 Orchestrator — `src/alan/core/orchestrator.py`

- `_CAPABILITY_HANDLERS` includes all affected capabilities, including `system_info → system.info` (`orchestrator.py:83`, `:116`).
- Direct-result branch runs before model routing (`orchestrator.py:385–387`).
- `_run_direct_result()` executes steps through the registry, records `tool_results`, counts memory hits, and emits `REQUEST_FINISHED` (`orchestrator.py:756–825`).
- `_execute_step()` passes only schema-validated arguments, checks `allowed_tools` again at execution time, records results, and treats explicit `memory.remember` as the user’s confirmation only in this path (`orchestrator.py:998–1121`).
- `Orchestrator._render()` renders lists with the readable renderer instead of `str(list)` (`orchestrator.py:1125`).
- `_render_tool_value()`, `_render_memory_content()`, `_render_memory_search_output()`, and `_render_direct_results()` produce readable text from authoritative output, not internal JSON or reprs (`orchestrator.py:1628–1715`).
- `_looks_like_raw_tool_call()` and `_safe_reply_for_raw_tool_call()` prevent model-invented tool JSON from reaching chat (`orchestrator.py:1717–1755`).
- Legacy Python reprs embedded in old memory episodes are normalized with `ast.literal_eval` at render time; no expression is evaluated (`orchestrator.py:1655–1675`).

### 5.3 Registry — `src/alan/tools/registry.py`

- `_preview_value()` and `_preview()` render list/dict payloads as readable text instead of `str(list)`, so `tool.finished` events no longer teach the memory observer Python repr syntax (`registry.py:155–175`).
- Existing `ToolRegistry.invoke()` remains the single dispatcher and permission gate (`registry.py:356`).

### 5.4 Tool specs — `src/alan/tools/standard.py`

- Registered tools include `filesystem.list`, `system.info`, memory tools, etc. (`standard.py:61–66`).
- `system.info` uses `executor=lambda: self._info()` so bound-method instrumentation and execution evidence observe the real call (`standard.py:259–271`).
- `memory.remember` writes real `MemoryItem` records and returns only id/level/stored (`standard.py:351–392`).

### 5.5 Desktop diagnostics — `src/alan/desktop/neon_server.py`

- Removed a function-local `from pathlib import Path` in `/api/sessions` that shadowed the module-level `Path` and broke `/api/diagnostics` (`neon_server.py:225`, `:275`). `/api/diagnostics` now returns HTTP 200 with runtime identity.

### 5.6 Previously preserved fixes

The following earlier fixes were left intact and re-verified where relevant:

- Narrowed VibeCoder intent, negated-VibeCoder guard, `allowed_tools` plumbing.
- Memory planner actions use `memory.search` / `memory.remember`; persistent writes use `L4_USER`/`GLOBAL`.
- URL intent is checked before source-file/VibeCoder intent; `web.open` never falls back to VibeCoder or `web.search`.
- Provider setup requires explicit configuration intent and sentence-scoped action/target matching; path-like key tokens are rejected.
- Web-service credentials are kept separate from chat-model credentials.

---

## 6. Regression tests

New suite: `tests/test_general_tool_dispatch.py`

Coverage:

- Exact reproduction request plans `fs_list` with the correct path and `direct_result=True`.
- Named `filesystem.read` and `system.info` plan correctly; named web/memory tools keep their actions.
- Negated tool name does not force a tool; affirmative VibeCoder still wins.
- Missing directory calls `LocalExecution.list_dir` once, reports `NotADirectoryError`, never creates the path, never calls the model, and never mentions VibeCoder.
- Existing directory returns real entries as bullet text, not a Python repr.
- `filesystem.read` returns real file content.
- `system.info` calls the registered executor and returns readable key/value text, not JSON.
- `web.open` calls the mocked backend with the URL and returns page content, not raw JSON.
- A failed tool does not trigger an unrelated registered tool.
- `allowed_tools` blocks `filesystem.list` and prevents execution.
- Explicit memory write persists; explicit search returns stored content without metadata.
- Legacy repr content inside a stored memory episode is rendered cleanly.

Command:

```powershell
& .\.venv\Scripts\python.exe -m pytest -q tests/test_general_tool_dispatch.py --tb=short
```

Result:

```text
16 passed, 3 subtests passed in 0.49s
```

Full suite:

```powershell
& .\.venv\Scripts\python.exe -m unittest discover -s tests
```

Result:

```text
Ran 1266 tests in 93.579s
FAILED (failures=16)
```

All 16 are pre-existing categories, with no new failure:

- 14 router/music-negation failures in `tests/test_core.py` (`test_negated_play_music`, etc.).
- 2 known desktop-secret wording failures in `tests/test_desktop_secrets.py`:
  - expected `OpenAI` in a refusal that intentionally says the provider could not be identified;
  - expected `:free` in a reply that reports OpenRouter is configured locally.

Full output: `C:\Users\joshi\AppData\Local\Temp\opencode\alan_unittest_full_final.txt`

---

## 7. Live Windows verification

Server identity from `/api/diagnostics` during the final run:

```json
{
  "pid": 16304,
  "ppid": 8580,
  "interpreter": "C:\\work\\Alan\\.venv\\Scripts\\python.exe",
  "project_root": "C:\\work\\Alan",
  "provider_setup_module": "C:\\work\\Alan\\src\\alan\\desktop\\credentials.py",
  "provider_setup_hash": "c91b4277cc84f897"
}
```

The diagnostics listener PID and the chat identity PID matched at `16304`, confirming the requests reached the updated venv server. Runtime identity files:

- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_live_diagnostics_final.json`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_live_status_final.json`

Driver and full result record:

- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_live_verify.ps1`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_live_verify_results.json`

Generated: `2026-11-20T07:04:31.2813021Z`  
Event-log range: lines `731–796` of `C:\work\Alan\data\logs\desktop-events.jsonl`

### 7.1 Results

| Check | Trace | Actual user-facing reply / evidence |
|---|---|---|
| Missing directory | `tr_b8a23045e7b0` | `[NotADirectoryError: C:\work\Alan\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920 is not a directory]` |
| Existing directory | `tr_cc95acc2304f` | Bullet list of `alpha.md` and `notes.txt` in the test-owned directory |
| `filesystem.read` | `tr_f7b7450ef9eb` | `ALAN live dispatch proof` |
| `memory.remember` | `tr_d1f696af873a` | `id: mem_98cf626d0ea6`, `level: L4_USER`, `stored: True` |
| `memory.search` | `tr_3fc60c422aed` | Stored content only; includes the marker and prior episodes, with no metadata or repr list |
| `web.open` | `tr_9017996e593a` | `URL: https://example.com`, `Title: Example Domain`, cached page body `HELLO` |
| `system.info` | `tr_17d5d8033f4b` | Readable key/value lines including Python/platform/provider/memory/risk fields |

The driver rejects any reply containing `to=...` tool-call syntax, `"tool":` JSON, or a Python/JSON list repr anywhere in the text. All seven replies passed those checks.

The missing directory was absent both before and after the request:

```text
missing_exists_before = False
missing_exists_after  = False
```

### 7.2 Dispatcher evidence

For every trace above, the event log contains the ordered sequence:

```text
plan.created → permission.requested → permission.granted (or browser approval for web.open)
→ tool.started → tool.finished / tool.failed → request.finished
```

Notable lines:

- Missing directory: `tool.started` at line 737, `tool.failed` with `error=NotADirectoryError` at line 738, `request.finished` at line 740.
- Existing directory: `tool.started` 748, `tool.finished` 749.
- `filesystem.read`: `tool.started` 758, `tool.finished` 759.
- `memory.remember`: `tool.started` 766, `tool.finished` 767.
- `memory.search`: `tool.started` 775, `tool.finished` 776.
- `web.open`: `permission.requested` 782, human approval posted, `tool.started` 783, `tool.finished` 784.
- `system.info`: `tool.started` 793, `tool.finished` 794.

This proves the registered dispatcher ran; model prose was not accepted as execution evidence.

---

## 8. Safety and cleanup

- No Git reset, checkout, clean, or destructive repository operation was performed.
- No user file was deleted or modified outside the named production/test files in this task.
- No credentials were entered or logged; no paid API calls were made.
- Provider setup was not triggered by the reproduction wording.
- The only directories removed were test-owned:
  - `C:\work\Alan\__ALAN_LIVE_TOOL_TEST_1ca4b8a2`
  - `C:\work\Alan\__ALAN_LIVE_TOOL_TEST_9165c308`
  - `C:\work\Alan\__ALAN_LIVE_TOOL_TEST_98821104`
- `C:\work\Alan\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920` remains absent.
- Test-created memory episodes and the live marker were intentionally left in the memory store because memory data is preserved.

---

## 9. Remaining limitations

- The 16 full-suite failures listed above predate this work and are outside the tool-dispatch scope.
- TTS sidecar warnings appeared because `scripts\tts-serve.ps1` / port `8182` are not running; they do not affect the reply payload.
- `web.open` returned a cached snapshot of `example.com`; that is the real configured backend output, not a fallback to search or VibeCoder.
- The verification server was stopped when the harness background shell timed out; no listener remains on `127.0.0.1:8767`. All live evidence was captured before shutdown.
