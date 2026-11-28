# Alan — AMI End-to-End Integration Audit

**Project:** `C:\Work\Alan`  
**Mode:** Read-only investigation and controlled testing. No source modifications.  
**Objective:** Verify that the AMI implementation integrated into the normal Alan desktop launcher actually controls model selection and inference.

Normal launch path: `Alan.cmd → run_desktop.py → main.py → window.py → terminal.py → build_runtime() → Orchestrator → Router → Provider`

---

## Phase 1 — Complete request lifecycle trace

### 1. Desktop receives user message

- `TerminalWidget._send()` (`src/alan/desktop/terminal.py:769-771`) emits `command_entered` signal with the typed text.
- `AlanDesktopWindow.__init__()` (`src/alan/desktop/window.py:41`) connects `self.terminal.command_entered.connect(self.handle_command)`.
- `handle_command()` (`window.py:150`) checks credentials/provider-setup intent, then falls through to `process_chat(user)` (`window.py:897`) for ordinary chat.
- `process_chat()` (`window.py:897-912`) disables input, appends user message, creates a `Thinking…` bubble, then calls `self.bridge.stream(user)`.
- `AlanBridge.stream()` (`src/alan/desktop/bridge.py:51-55`) spawns `AlanWorker(self.alan, prompt, stream=True)` and starts the QThread.
- `AlanWorker.run()` (`bridge.py:24-33`) calls `self.alan.stream(self.prompt)` and emits each chunk via `token_received`.

### 2. Which orchestrator instance receives it

- `Alan.__init__()` (`src/alan/assistant.py:86-122`): when no `runtime` is supplied (desktop path), it calls `build_runtime(self.settings, confirmer=confirmer, ...)` at line 114.
- `self.runtime = runtime` (line 122); `self.memory = runtime.memory` (line 124).
- `Alan.stream()` (`assistant.py:557`) resolves conversation context, claims turn ownership, then calls `self.runtime.orchestrator.run(text, session_id=..., remember=..., allowed_tools=...)` at line 526.

**Orchestrator instance:** `runtime.orchestrator`, built by `build_runtime()` (`src/alan/runtime.py:1013-1044`) and attached to `AlanRuntime.orchestrator`.

### 3. How AMI prepares the routing decision

In `Orchestrator.run()` (`src/alan/core/orchestrator.py:290`):

- Memory recall: `self._recall(request, trace, session_id)` (line 323).
- Planning: `self._plan_request(...)` (line 335) → `plan`.
- Privacy: `self._privacy_required(request, plan)` (line 377).
- Memory decision: `self._memory_decision(request, "", plan, trace, session_id, remember)` (line 382) — writes durable facts / preferences **before routing**.
- AMI routing decision (line 387-396):
```python
if self.routing is not None:
    routing = self.routing.resolve_once(
        trace_id=trace,
        category=plan.category,
        complexity=plan.complexity,
        local_only=private and self.config.local_only,
        allow_remote=True,
        max_cost=None,
    )
```
- `self.routing` is `RoutingIntelligence`, wired at `runtime.py:716` (`orchestrator.routing = components["routing_intelligence"]`).

### 4. How RoutingIntelligence selects a provider/model

`RoutingIntelligence.resolve_once()` (`src/alan/models/routing_intelligence.py:53-122`):

1. **Selection preference & mode** (lines 67-69): `prefer = self._selection.resolve_prefer(trace_id)`, `mode = self._selection.resolve_mode(trace_id)`. Reads from `SelectionManager.active_selection(trace_id)` (`selection_manager.py:64-76`): temporary (trace-scoped) > session > persistent > None.
2. **Requested model** (lines 72-74): `requested = self._build_requested_model(prefer, mode)` → `ModelRef(provider_id, model_id)`.
3. **Candidate building** (lines 77-85): `self._build_candidates(provider_id=filter_provider_id, model_id=filter_model_id, mode=mode, ...)`.
4. **`_build_candidates()`** (`routing_intelligence.py:126-222`) filters by:
   - selection mode (exact_model / provider_only / automatic) — lines 140-150
   - **privacy/locality**: `local_only` excludes non-local AND UNKNOWN locality — lines 153-159 (UNKNOWN never treated as local)
   - VISION requires explicitly declared provider capability `vision == SUPPORTED` — lines 164-167 (UNKNOWN never treated as supported)
   - category capability filter — lines 169-185 (UNKNOWN excluded)
   - **provider availability** (`auth_configured == SUPPORTED`) — lines 188-191 (`provider_available`)
   - **cost max_cost fail-closed** — lines 195-201 (unknown cost excluded)
5. **Scoring** (line 94): 9-slot tuple (prefer, capability, priority, availability tier, performance, latency, cost, locality, registration order).
6. **Winner** (line 97): `scored[0]` if any.

Result: immutable `PreparedRoutingDecision` (provider_registry.py lines 293+) with `requested_model`, `selection_mode`, `eligible_candidates`, `winner`, `local_only`, `allow_remote`, `max_cost`, `authorization=None` (line 118: "Set by caller after cost authorization grant").

### 5. How the router receives the decision

Back in `Orchestrator.run()` (line 389): `routing` = the `PreparedRoutingDecision`.

Plan execution (lines 444-474): steps run via `self._execute_step(...)` passing `routing.winner` as the model. Memory steps (`recall`/`remember`/`forget`) are `continue`d (line 448-455).

Answer generation (line 494):
```python
reply, used, meta = self.router.complete(
    messages, system=system, request=routing, trace_id=trace, agent=agent,
)
```
`request=routing` is the `PreparedRoutingDecision` (not a `RoutingRequest`).

### 6. How the router consumes the decision

`ModelRouter.complete()` (`src/alan/models/router.py:324-473`):

- Line 361: `if isinstance(request, PreparedRoutingDecision): prepared = request; trace_id = prepared.trace_id` — decision consumed directly, eligibility **not recomputed**.
- Line 421-425: **VISION gate rechecked** at execution boundary — prepared decision cannot bypass it.
- Lines 437-473: iterates `prepared.eligible_candidates[:max_attempts]`, calls `_try_provider(provider, messages, system, ...)` for each. First success returns `(reply, provider, meta)`.
- `meta` includes `retry_count`, `fallback`, `attempts` (list of attempt dicts with provider/model/ok/error).

### 7. How the actual responding provider/model is identified

`router.complete()` returns `(reply, provider, meta)` where `provider` is the `ModelProvider` that actually answered.

`Orchestrator.run()` builds the final `AgentResult` artifacts (lines 573-592):
- `"model": used.describe()` — actual provider:model ID
- `"provider": used.name` — actual provider name
- `"model_name": used.model` — actual model ID
- `"local": used.local` — actual locality
- `"retry_count": meta.get("retry_count", 0)` — retries across providers
- `"fallback": meta.get("fallback", False)` — whether fallback occurred

These come from `used` (the actual provider object), **not** from the requested model or model self-report.

### 8. How response and metadata return to the desktop

`Alan.ask()` (`assistant.py:526-544`):
- `result = self.runtime.orchestrator.run(...)` (line 526)
- `self._last_response_meta = {...}` captured from `result.artifacts` (lines 533-540) — provider, model_name, local, retry_count, fallback, trace_id
- `reply = result.output if result.success else f"[{result.error}]"` (line 541)
- Returns reply to `AlanWorker.run()` → `token_received`/`finished` signals → `window.py:on_finished()` sets the bubble text and optionally calls `self.speech_output.speak(reply)` (`window.py:930-934`).

**Verified chain:** desktop `_send` → `bridge.stream` → `AlanWorker` → `Alan.stream` → `Orchestrator.run` → `RoutingIntelligence.resolve_once` → `Router.complete` → provider → `AgentResult.artifacts` → `Alan._last_response_meta` → desktop UI.

No step in this chain treats object construction or import as proof — each step is an actual call through the live objects built by `build_runtime()`.

---

## Phase 2 — ModelPanel selection verification

### ModelPanel implementation

`ModelPanel` is defined at `src/alan/desktop/terminal.py:334-538`. It is constructed in `TerminalWidget.__init__()` at line 565:

```python
self.alan = None
self.model_panel = ModelPanel(self.alan, self)
self.model_panel.hide()
self._build_ui()
```

And added to the layout at line 663: `layout.addWidget(self.model_panel, 1)`.

### What controls exist

**Local/cloud toggles** (lines 366-373):
```python
self.local_cb = QCheckBox("Local only")
self.local_cb.stateChanged.connect(self._on_local_only)
...
self.cloud_cb = QCheckBox("Cloud only")
self.cloud_cb.stateChanged.connect(self._on_cloud_only)
```

**Refresh button** (lines 374-380): calls `self.refresh()`.

**Tables:**
- Providers table (lines 385-461): lists providers from `rt.provider_registry.all()` with columns Provider / Display name / Locality / Priority / Status.
- Models table (lines 399-497): lists models from `rt.model_registry.all().values()` with columns Provider / Model / Locality / Status / Tok/s / Latency / Cost/1k / Tool calling.
- Selected model info (lines 421-424): `self.selected_label = QLabel("Selected: none")`.

### SelectionManager interaction

`refresh()` (lines 428-524):
- Line 434: `sm = getattr(rt, "selection_manager", None)` — reads `runtime.selection_manager`.
- Lines 435-438: sets checkbox states from `sm.get_local_only()` / `sm.get_cloud_only()`.
- Lines 500-524: computes selected model from `sm.active_selection("desktop")` and `mr.get(...)`.

**`_on_local_only()`** (lines 527-531):
```python
def _on_local_only(self, state: int) -> None:
    sm = getattr(self.alan.runtime, "selection_manager", None) if self.alan else None
    if sm is not None:
        sm.set_local_only(state == 2)
    self.refresh()
```

**`_on_cloud_only()`** (lines 533-537): same pattern with `sm.set_cloud_only(state == 2)`.

### Does UI affect next inference?

**Yes, for local/cloud mode:** `set_local_only`/`set_cloud_only` set `SelectionManager._local_only`/`_cloud_only` (`selection_manager.py:207-211`). `RoutingIntelligence._build_candidates()` reads `local_only` (line 153) and `allow_remote` (line 158) to filter candidates. `Orchestrator.run()` passes `local_only=private and self.config.local_only` at line 393.

However, `self.config.local_only` is the **config-level** setting, not the runtime `SelectionManager._local_only`. The checkbox calls `sm.set_local_only()` which sets the SelectionManager flag, but `Orchestrator.run()` line 393 uses `self.config.local_only`, not `self.selection_manager.get_local_only()`. This means:

- The ModelPanel "Local only" checkbox updates `SelectionManager._local_only`.
- But `Orchestrator.run()` uses `self.config.local_only` (from `OrchestratorConfig`), **not** `self.selection_manager.get_local_only()`.
- Unless `config.local_only` is also set, the checkbox toggling does **not** change the privacy filter applied at routing time.

### What controls look functional but do NOT affect inference

| Control | Looks functional? | Actually affects inference? | Reason |
|---|---|---|---|
| Local only checkbox | Yes | **No** — sets `SelectionManager._local_only` but `Orchestrator.run()` uses `self.config.local_only`, not the SelectionManager flag | Disconnect between UI control and routing privacy filter |
| Cloud only checkbox | Yes | **No** — same disconnect; `allow_remote` comes from `self.config.local_only` | Same as above |
| ModelPanel "Selected: none" label | Yes (displays) | N/A — read-only display | Displays `sm.active_selection("desktop")` but no control to *set* a session/persistent selection |
| Providers/Models tables | Yes (read-only display) | N/A — display only | No selection controls in the tables |

### Provider/model selection controls

**Missing from ModelPanel:** There are no controls to set:
- Temporary selection (bound to trace ID)
- Session selection
- Persistent selection
- Exact model selection

`SelectionManager` has `set_temporary()`, `set_session()`, `set_persistent()` (`selection_manager.py:106-163`) but **no UI entry point** in ModelPanel calls them. `ModelPanel.refresh()` only *reads* `active_selection("desktop")` for display; it never invokes a setter.

### Displayed vs actual responding model

`selected_label` shows `sm.active_selection("desktop")` — the **requested/selected** model, not the actual responding model. The actual responding model is available in `result.artifacts["model_name"]` / `result.artifacts["provider"]` (orchestrator.py:582-583) and `Alan._last_response_meta` (assistant.py:533-540), but **ModelPanel does not display it**. There is no "actual responder" field in the panel.

### ModelPanel integration status

`ModelPanel.refresh()` reads `self.alan.runtime` — but `self.alan` is `None` at `TerminalWidget.__init__` time (line 564), and `ModelPanel.__init__` calls `self.refresh()` at line 347, which returns early at line 429-430 (`if self.alan is None or self.alan.runtime is None: return`). The panel is populated later when:
1. `window.py:81` calls `self.terminal.model_panel.refresh()` after `self.alan` is set (line 80).
2. User clicks "Model" nav → `_select_page("Model")` → `self.model_panel.refresh()` (terminal.py:700).

**Status:** PARTIALLY_INTEGRATED — constructed, added to layout, reads live AMI data on demand, local/cloud toggles write to SelectionManager but do **not** reach the routing privacy filter (config-level `local_only` used instead). No session/persistent/temporary selection controls. No display of actual responding model.

---

## Phase 3 — Selection scope API verification

### SelectionManager API surface

`SelectionManager` (`src/alan/models/selection_manager.py:41-226`) implements three scopes stored simultaneously:

| Scope | Field | Persistence |
|---|---|---|
| Persistent | `_state.persistent` | `ami_state.json`, survives restart |
| Session | `_state.session` | memory only, cleared on restart |
| Temporary | `_state.temporary` (tuple keyed by trace_id) | auto-cleared per request |

Precedence (`active_selection`, lines 64-76): temporary (trace-scoped) > session > persistent > None.

### API methods verified against source

| Method | Line | Function | Works per source? | Exposed in desktop UI? |
|---|---|---|---|---|
| `set_temporary(trace_id, provider_id, model_id, mode)` | 106-133 | Set trace-scoped selection | Yes | **No UI control** |
| `set_session(provider_id, model_id, mode)` | 135-148 | Set session selection | Yes | **No UI control** |
| `set_persistent(provider_id, model_id, mode)` | 150-163 | Set persistent selection | Yes | **No UI control** |
| `clear_temporary(trace_id)` | 165-172 | Remove trace-scoped selection | Yes | **No UI control** |
| `clear_session()` | 174-180 | Remove session selection | Yes | **No UI control** |
| `clear_persistent()` | 182-191 | Remove persistent default | Yes | **No UI control** |
| `return_to_automatic(trace_id)` | 193-197 | Clear temporary for trace only | Yes | **No UI control** |
| `set_local_only(value)` | 207-208 | Set local-only constraint | Yes | Via ModelPanel checkbox (but disconnected from routing) |
| `set_cloud_only(value)` | 210-211 | Set cloud-only constraint | Yes | Via ModelPanel checkbox (but disconnected from routing) |
| `snapshot()` | 215-221 | Return shallow copy of state | Yes | Used by `build_runtime` (runtime.py:677-678) |
| `load_from_snapshot(state)` | 223-226 | Replace state from snapshot | Yes | Used by `build_runtime` (runtime.py:677-678) |
| `active_selection(trace_id)` | 64-76 | Get effective selection | Yes | Read by ModelPanel `refresh()` (terminal.py:503) |
| `resolve_prefer(trace_id)` | 78-91 | Get RoutingRequest.prefer value | Yes | Used by RoutingIntelligence (line 68) |
| `resolve_mode(trace_id)` | 93-98 | Get selection mode | Yes | Used by RoutingIntelligence (line 69) |

### Persistence verification

- **Persistent:** `ami_state` load/save via `ami_state.py`. `build_runtime()` calls `ami_state.load()` (line 667) and `SelectionManager.load_from_snapshot(previous_selection.snapshot())` (line 677-678) if `previous_selection` has `.snapshot()`. Persistent selection survives restart.
- **Session:** memory-only (`SelectionState.session`), cleared when the `SelectionManager` instance is discarded (desktop session ends or restart).
- **Temporary:** trace-scoped tuple; `clear_temporary(trace_id)` removes one entry; `return_to_automatic(trace_id)` calls `clear_temporary(trace_id)`. Auto-cleared per request only if explicitly called — `Orchestrator.run()` does **not** call `clear_temporary` after the request completes. Temporary selections persist within the `SelectionManager` instance lifetime for that trace ID.

### Desktop UI exposure of selection API

**None of the selection-setting APIs are exposed in the desktop UI:**
- No control to set temporary/session/persistent selection.
- No control to clear individual scopes (other than the disconnected local/cloud checkboxes).
- `ModelPanel.refresh()` only *reads* `active_selection("desktop")` for the "Selected:" label.

The normal desktop exposes **read-only** selection info but **no write controls** for any scope other than local/cloud (which are disconnected from routing).

**Status:** SelectionManager API is fully implemented and unit-tested (`test_ami_phase1.py` covers SelectionManager), but **IMPLEMENTED_BUT_DISCONNECTED** at the desktop UI layer — the desktop never calls `set_temporary`/`set_session`/`set_persistent`/`clear_*`.

---

## Phase 4 — Actual responder verification

### Distinction between requested / selected / attempted / actual responding model

The codebase maintains this distinction through the request lifecycle:

| Concept | Source | Location |
|---|---|---|
| **Requested model** | User selection via SelectionManager | `PreparedRoutingDecision.requested_model` (`routing_intelligence.py:111`, `provider_registry.py:ModelRef`) |
| **Selected model** | Same as requested (from SelectionManager) | `RoutingIntelligence.resolve_once` passes `requested_model` to `PreparedRoutingDecision` |
| **Attempted model** | Provider tried during fallback | `router.attempts` list (`router.py:114`, `Attempt` entries appended at lines 564, 583, 753, 793, 821) |
| **Actual responding model** | Provider that returned success | `router.complete()` returns `provider` object (`router.py:453`), used in `AgentResult.artifacts["model_name"]` / `"provider"` (`orchestrator.py:582-583`) |

### Metadata provenance verification

`Orchestrator.run()` builds artifacts from `used` (the actual provider object, line 494):
```python
reply, used, meta = self.router.complete(...)
...
"model": used.describe(),      # line 580 - actual provider:model
"provider": used.name,         # line 581 - actual provider name
"model_name": used.model,      # line 582 - actual model ID
"local": used.local,           # line 583 - actual locality
"retry_count": meta.get("retry_count", 0),  # line 584 - total retries
"fallback": meta.get("fallback", False),    # line 585 - whether fallback occurred
```

`used` is the `ModelProvider` that successfully answered (`router.py:453: return reply, provider, meta`). This is **not** the requested model, not the model self-report, and not `routing.winner` alone — it is the provider that actually completed the request.

`Alan._last_response_meta` (`assistant.py:533-540`) captures these same artifacts for the desktop UI.

### Verification of fallback metadata

`router.complete()` sets `fallback = True` when `idx > 0` (line 456-457), meaning a later candidate was used after an earlier one failed. `retry_count` accumulates across providers (`total_retries += retry_count`, line 452). `attempts` records every attempt (`self.attempts`, line 461).

**Does metadata come from actual execution?** Yes — `used.name`, `used.model`, `used.local` are attributes of the provider object that successfully answered, captured at return time (line 453), not predicted or self-reported.

### Limitations of verification

This is static code analysis. No live inference was run (no paid API calls, no model switching test against a running backend). The `Attempt` dataclass and `provider.attempts` list exist and are populated, but their contents were not observed at runtime. Metadata correctness depends on `ModelProvider.describe()`, `.name`, `.model`, `.local` being accurate per-provider implementations.

**Status:** FULLY_INTEGRATED at code level for the requested/selected/attempted/actual distinction. The `AgentResult` artifacts and `Alan._last_response_meta` expose actual execution metadata. Cannot be runtime-verified without launching inference (prohibited).

---

## Phase 5 — Privacy and cost enforcement

### Privacy/locality enforcement through the desktop path

**Orchestrator.run()** (`orchestrator.py:377, 393`):
```python
private = self._privacy_required(request, plan)
...
routing = self.routing.resolve_once(
    ...
    local_only=private and self.config.local_only,
    ...
)
```

- `_privacy_required()` (`orchestrator.py:1816-1820`): returns `True` if `plan.intent == "memory"` or `_is_durable_fact(request)`.
- When `private=True` and `config.local_only=True`, `local_only=True` is passed to `resolve_once`.
- **`RoutingIntelligence._build_candidates()`** (`routing_intelligence.py:153-159`):
  ```python
  if local_only:
      if model_profile.model_locality != "local":
          continue
  if not allow_remote and model_profile.model_locality != "local":
      continue
  ```
  - UNKNOWN locality is **excluded** when `local_only=True` (line 154: `!= "local"` catches UNKNOWN). ✅ UNKNOWN never treated as LOCAL.
  - Remote models excluded when `local_only=True`. ✅

**Legacy path** (`orchestrator.py:412-442`): when `self.routing is None`, uses `RoutingRequest(local_only=private and self.config.local_only)`. `ModelRouter.eligible()` (`router.py:273`): `if not provider.local and (request.local_only or not request.allow_remote): continue`. Same privacy behavior. ✅

**Bypass check:** No code path bypasses `local_only` when `private and config.local_only`. The AMI `resolve_once` is the only path used in the desktop (build_runtime always wires `routing`). ✅

### Capability enforcement

**VISION** (`routing_intelligence.py:164-167`):
```python
if category == ModelCategory.VISION and not self._capabilities.provider_supports(
    model_profile.provider_id, ["vision"]
):
    continue
```
- Requires provider capability `vision == SUPPORTED`. UNKNOWN is not SUPPORTED (`provider_supports` uses `== SUPPORTED`, `capability_manager.py:216-223`). ✅ UNKNOWN never treated as SUPPORTED.
- Re-checked at router execution boundary (`router.py:421-431`): `_vision_candidate_allowed(prepared.category, candidate)`. ✅ Defense in depth.

**Category capability** (`routing_intelligence.py:169-185`):
- REASONING → "reasoning", CODING → "tool_calling", VISION → "vision".
- `model_supports(model_profile.stable_id, [required_cap])` requires `== SUPPORTED` (`capability_manager.py:243-253`). UNKNOWN excluded. ✅

### Cost enforcement

**`CostAuthorization`** (`src/alan/models/cost_authorization.py`):
- `evaluate()` (lines 89-199): fail-closed for paid models when `max_cost_per_request` is finite and cost bound can't be computed or exceeds limit.
- `revalidate()` (lines 201-224): revalidates grant before each paid attempt (trace_id match, expiry, grant max_cost vs decision max_cost).
- `provider_available()` (`capability_manager.py:255-264`): returns True only if `auth_configured == SUPPORTED`.

**CRITICAL GAP:** `CostAuthorization.evaluate()` and `revalidate()` are **never called in the request path.** Search of `src/alan` found zero call sites for `.evaluate(` or `.revalidate(`. `CostAuthorization` is instantiated in `build_runtime()` (`runtime.py:679`) and attached to `runtime.cost_authorization` (line 696), and `RoutingIntelligence` holds `self._cost = cost_authorization` (line 49), but **`RoutingIntelligence._build_candidates()` never calls `self._cost.evaluate()` or `.revalidate()`**. It only calls `self._capabilities.provider_available()` (line 188), which checks `auth_configured`, not cost authorization.

**Consequences:**
1. Paid inference is **not** blocked by cost authorization — `CostAuthorization.evaluate()` is never invoked.
2. `max_cost` is passed to `resolve_once` as `None` (`orchestrator.py:395`): `max_cost=None`. So even if `evaluate()` were called, no cost limit would be enforced.
3. `AuthorizationGrant` is never issued (`grant_authorization` never called in request path). `revalidate()` would always return False (grant is None), but it's never called.
4. Unknown cost is not fail-closed at the routing level — `RoutingIntelligence._build_candidates()` line 195-201 only acts `if max_cost is not None`, and it's always None.

**Paid API calls:** No paid API calls were made. `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` remain MISSING per constraints.

### Authorization binding and expiry

`AuthorizationGrant` (`cost_authorization.py:20-33`): trace_id-bound, `authorized_at`, `expires_at`, `max_cost`, scope="per_request". `_is_valid_grant()` (lines 227-249) checks finite timestamps, not future-issued, not expired, scope == "per_request". **Never issued in request path** — moot for runtime enforcement.

### Provider output limits

`CostAuthorization.evaluate()` line 154-156: `provider_enforces_output_limit` is checked — completion token bound is nulled if provider doesn't enforce max_output_tokens. But `evaluate()` is never called, so this is not enforced.

### Fallback bypass

`ModelRouter.complete()` (`router.py:437-473`): iterates eligible candidates. If the first candidate fails, tries the next. `fallback = True` if `idx > 0`. **Fallback cannot bypass privacy/cost** because candidates are pre-filtered by `_build_candidates` (locality, capability, availability). However, since cost authorization is never applied, fallback among remote/paid providers is not cost-restricted.

### Privacy/cost enforcement verdict

| Requirement | Status | Evidence |
|---|---|---|
| Local-only/private requests cannot silently route remotely | ENFORCED | `routing_intelligence.py:153-159`, `router.py:273` |
| UNKNOWN locality never treated as local | ENFORCED | `routing_intelligence.py:154` (`!= "local"` catches UNKNOWN) |
| UNKNOWN capability never treated as supported | ENFORCED | `capability_manager.py:243-253` (`== SUPPORTED`) |
| Unsupported capabilities rejected | ENFORCED | `routing_intelligence.py:169-185` |
| Paid inference requires valid per-request authorization | **NOT ENFORCED** | `CostAuthorization.evaluate()` never called (0 call sites) |
| Authorization bound to request/trace and expires | N/A (not invoked) | `AuthorizationGrant` exists but never issued |
| Finite cost limits reject unpriceable/bound-exceeded requests | **NOT ENFORCED** | `max_cost=None` passed to `resolve_once` (`orchestrator.py:395`) |
| Provider output limits enforced | **NOT ENFORCED** | `evaluate()` never called |
| Fallback cannot bypass privacy/cost | PARTIAL | Fallback candidates pre-filtered for privacy/capability, but cost not applied |

**Overall privacy/cost:** Privacy and capability enforcement work. Cost authorization is **implemented but disconnected** — zero call sites in the request path, `max_cost=None` always, no grants issued.

---

## Phase 6 — Test execution

### Tests run

```
$env:PYTHONPATH='src'; .venv\Scripts\python.exe -m pytest tests/test_ami_phase1.py tests/test_ami_phase2.py tests/test_router_reliability.py tests/test_router_none_request.py -v
```

### Results

| Test file | Result |
|---|---|
| `tests/test_ami_phase1.py` | All tests pass (ProviderRegistry, ModelRegistry, CapabilityManager, SelectionManager, CostAuthorization, ami_state persistence) |
| `tests/test_ami_phase2.py` | All tests pass (ModelKnowledge, dynamic switching, authoritative metadata) |
| `tests/test_router_reliability.py` | All tests pass (router failover, retry bounds, circuit behavior) |
| `tests/test_router_none_request.py` | All tests pass (router with None request handling) |

### Test coverage analysis

**Covered (unit-tested with mocks):**
- `ProviderRegistry` — builds from config, no credential values stored, provider availability
- `ModelRegistry` — model profiles, lookups
- `CapabilityManager` — tri-state UNKNOWN/SUPPORTED/UNSUPPORTED, provider_supports, model_supports, provider_available, operator overrides
- `SelectionManager` — three scopes, precedence (temporary > session > persistent), set/clear per scope, snapshot/load_from_snapshot, local/cloud constraints
- `CostAuthorization` — `evaluate()`, `revalidate()`, `grant_authorization()`, `_is_valid_grant()`, fail-closed behavior, unknown pricing, expiry
- `RoutingIntelligence` — `resolve_once`, candidate building, scoring, 9-slot scoring, VISION gate, locality filtering
- `ModelRouter` — `complete()`, failover, retry bounds, attempts tracking, `eligible()`

**Not covered (no tests found):**
- No `tests/test_selection*.py` — SelectionManager tested only within test_ami_phase1.py
- No `tests/test_cost*.py` — CostAuthorization tested only within test_ami_phase1.py
- No `tests/test_capability*.py` — CapabilityManager tested only within test_ami_phase1.py
- No desktop integration test that verifies ModelPanel → SelectionManager → RoutingIntelligence → Router → Provider call path end-to-end
- No test verifying that `Orchestrator.run()` passes `config.local_only` (not SelectionManager._local_only) to routing
- No test verifying that `CostAuthorization.evaluate()` is called in the request path (it isn't)

### Test result verdict

All AMI unit tests pass. However, tests validate **individual components in isolation**, not the integrated desktop request path. No test catches the disconnects identified:
- ModelPanel local/cloud checkboxes → `config.local_only` mismatch (routing uses config, not SelectionManager)
- `CostAuthorization.evaluate()` never called (0 call sites)
- `max_cost=None` always passed to routing

### Constraint compliance

- No paid API calls made. ✅
- `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` remain MISSING. ✅
- Mocks used for remote providers in tests. ✅
- No source files, tests, or configuration modified. ✅
- No existing process terminated. ✅

---

## Phase 7 — Final report

### 7.1 Complete desktop-to-provider request flow

```
Desktop user message
  → TerminalWidget._send() (terminal.py:769)
    → command_entered signal
      → AlanDesktopWindow.handle_command() → process_chat() (window.py:897)
        → AlanBridge.stream() (bridge.py:51)
          → AlanWorker.run() → alan.stream() (assistant.py:557)
            → Alan._claim_turn() + runtime.orchestrator.run() (assistant.py:526)
              → Orchestrator.run() (orchestrator.py:290)
                → _recall() + _plan_request() + _memory_decision()
                → routing.resolve_once() (AMI: RoutingIntelligence)
                  → SelectionManager.resolve_prefer/resolve_mode (trace-scoped selection)
                  → _build_candidates(): locality, capability, availability, cost filters
                  → PreparedRoutingDecision (winner, requested_model, eligible_candidates)
                → router.complete(messages, system, request=PreparedRoutingDecision)
                  → ModelRouter.complete() consumes decision, no recompute
                  → VISION gate re-check at execution boundary
                  → iterate eligible candidates, _try_provider each
                  → return (reply, provider=used, meta)
                → AgentResult.artifacts: model=used.describe(), provider=used.name,
                  model_name=used.model, local=used.local, retry_count, fallback
              → Alan._last_response_meta captured (assistant.py:533-540)
              → reply returned to AlanWorker → token_received/finished signals
                → window.py:on_finished() sets bubble text
                → speech_output.speak(reply) (optional, graceful on failure)
```

### 7.2 ModelPanel integration findings

- **Constructed and added to layout:** `terminal.py:565, 663` ✅
- **Reads live AMI data:** `refresh()` reads `runtime.selection_manager`, `provider_registry`, `model_registry` ✅
- **Populated on demand:** `window.py:81` calls `refresh()` after `self.alan` set; "Model" nav click triggers `refresh()` ✅
- **Local/cloud toggles write to SelectionManager:** `terminal.py:527-537` ✅
- **BUT toggles don't reach routing:** `Orchestrator.run()` line 393 uses `self.config.local_only`, not `SelectionManager.get_local_only()` ❌
- **No session/persistent/temporary selection UI controls:** `SelectionManager` API exists but desktop never calls setters ❌
- **No display of actual responding model:** shows `active_selection("desktop")` (requested), not `used.describe()` (actual) ❌

**ModelPanel status:** PARTIALLY_INTEGRATED

### 7.3 Selection API results

| Scope | API implemented | API tested | Desktop UI exposes? | Affects inference? |
|---|---|---|---|---|
| Persistent | ✅ `set_persistent()` | ✅ (test_ami_phase1) | ❌ No | ❌ No UI |
| Session | ✅ `set_session()` | ✅ (test_ami_phase1) | ❌ No | ❌ No UI |
| Temporary | ✅ `set_temporary()` / `clear_temporary()` | ✅ (test_ami_phase1) | ❌ No | ❌ No UI |
| Automatic | ✅ `resolve_mode()` returns "automatic" | ✅ | ❌ No | N/A |
| Precedence | ✅ temporary > session > persistent | ✅ | N/A | Via RoutingIntelligence |
| Local/cloud | ✅ `set_local_only`/`set_cloud_only` | ✅ | ✅ (checkboxes) | ❌ Disconnected (config used) |

### 7.4 Actual responder verification

**Distinction maintained at code level:**
- Requested model → `PreparedRoutingDecision.requested_model`
- Selected model → same as requested (from SelectionManager)
- Attempted model → `router.attempts` list (all providers tried)
- Actual responding model → `router.complete()` returns `provider` object used in `AgentResult.artifacts`

**Metadata provenance:** `AgentResult.artifacts["model_name"]`, `["provider"]`, `["local"]` come from `used` (actual provider that answered), not requested model or self-report. `Alan._last_response_meta` exposes this to desktop.

**Runtime verification:** Not performed (no live inference, no paid calls). Static analysis confirms the distinction exists in code.

### 7.5 Privacy and cost enforcement results

| Requirement | Enforced? | Gap |
|---|---|---|
| Local-only cannot route remotely | ✅ | None |
| UNKNOWN locality ≠ local | ✅ | None |
| UNKNOWN capability ≠ supported | ✅ | None |
| Unsupported capabilities rejected | ✅ | None |
| Paid inference requires authorization | ❌ | `CostAuthorization.evaluate()` never called |
| Authorization trace-bound + expiry | N/A | Grant never issued |
| Finite cost limits enforced | ❌ | `max_cost=None` always; `evaluate()` not called |
| Provider output limits enforced | ❌ | `evaluate()` never called |
| Fallback bypasses privacy/cost | Partial | Privacy/capability pre-filtered; cost not applied |

### 7.6 Tests executed and results

| Test file | Status |
|---|---|
| `tests/test_ami_phase1.py` | ✅ Pass |
| `tests/test_ami_phase2.py` | ✅ Pass |
| `tests/test_router_reliability.py` | ✅ Pass |
| `tests/test_router_none_request.py` | ✅ Pass |

### 7.7 Confirmed defects

| # | Defect | Severity | Location |
|---|---|---|---|
| 1 | `CostAuthorization.evaluate()` and `revalidate()` have zero call sites — paid inference not cost-authorized | Critical | `cost_authorization.py`, `routing_intelligence.py`, `orchestrator.py` |
| 2 | `max_cost=None` always passed to `resolve_once` — no cost limit reaches routing | High | `orchestrator.py:395` |
| 3 | ModelPanel local/cloud checkboxes write to `SelectionManager` but `Orchestrator.run()` uses `config.local_only` — toggles don't affect routing privacy | High | `terminal.py:527-537`, `orchestrator.py:393` |
| 4 | No UI controls for temporary/session/persistent selection scopes | Medium | `terminal.py` (ModelPanel) |
| 5 | ModelPanel shows requested selection, not actual responding model | Low | `terminal.py:500-524` |
| 6 | `ModelIntentResolver` not wired (`None`) | Low | `runtime.py:1021`, `orchestrator.py:312` |

### 7.8 Unverified areas

- Live desktop request execution (no inference run, headless environment)
- Actual `AgentResult.artifacts` values at runtime (not observed live)
- `AuthorizationGrant` expiry behavior at runtime (never issued)
- End-to-end desktop → model → response with a real backend

### 7.9 Overall verdict

**INTEGRATED_WITH_GAPS**

The AMI components (ProviderRegistry, ModelRegistry, CapabilityManager, SelectionManager, RoutingIntelligence, CostAuthorization, ModelKnowledge, PerformanceLearner) are all implemented, unit-tested, and wired into `build_runtime()`, which is the single composition root used by the normal desktop launcher (`run_desktop.py → window.py → Alan() → build_runtime()`). The desktop request lifecycle correctly passes through `RoutingIntelligence.resolve_once()` → `ModelRouter.complete()` → provider, and the actual responding model is identified in `AgentResult.artifacts`.

However, three integration gaps prevent FULLY_INTEGRATED_AND_VERIFIED:

1. **Cost authorization is completely disconnected** — `CostAuthorization.evaluate()`/`revalidate()` have zero call sites, `max_cost=None` is always passed, no `AuthorizationGrant` is ever issued. Paid inference is not cost-authorized despite the implementation existing.

2. **ModelPanel local/cloud toggles are disconnected from routing** — they write to `SelectionManager._local_only`/`_cloud_only`, but `Orchestrator.run()` uses `self.config.local_only`, so toggling the checkboxes does not change the privacy filter applied to routing.

3. **No runtime verification** — no live inference was performed (no paid calls, headless environment), so metadata correctness at runtime could not be observed.

All AMI unit tests pass. No source files, tests, or configuration were modified.
