# Phase 3A — Integration Plan

Date: 2026-11-22
Project: `C:\work\Alan` (Alan)
Target context: OPPO A9 2020 / CPH1938 / Android 11 / ADB serial `QCAENF75C65P8SPB`
Phase status: **complete, read-only**. No source files were modified. No tests were run. No physical-device actions were performed.

This plan records the minimum integration seams for Phase 3 Intelligent Phone
Interaction and the order for Phase 3B-3D. It documents **where** future changes
belong; it does not implement them. Everything under "Proposed changes" is
`PROPOSED`. Current behavior is labeled `IMPLEMENTED`.

## Status legend

| Label | Meaning |
| --- | --- |
| `IMPLEMENTED` | Confirmed directly in the inspected source. |
| `MISSING` | Searched for and not found in the inspected source. |
| `PROPOSED` | Design recommendation only; not implemented in Phase 3A. |
| `CONSTRAINT` | Existing restriction that must remain in force. |
| `RISK` | Reliability or security concern grounded in the inspected code. |

## 1. Scope and non-goals

This plan deliberately reuses the existing Alan architecture. It does **not**
propose to:

- redesign or rebuild Alan
- create a second vision engine, model router, transport, permission system,
  event bus, or executor
- replace the orchestrator or planner
- modify `scripts/phone-gate.ps1` or the phone gate
- enable phone autonomy or change its config defaults
- add `phone.locate`, typing, HOME/non-BACK keys, or any external communication
- perform physical-device actions

The single integration principle: **add narrow adapters and observation data,
and keep every decision inside the existing tool/gate/executor path.**

## 2. Files and classes inspected

| Area | Files inspected |
| --- | --- |
| Runtime composition | `src/alan/runtime.py` (`build_gate`, bus construction, `ToolRegistry`, `build_provider`/`build_router`, phone/vision construction and registration, `close`, `phone_pause/kill/resume`). |
| Tool invocation | `src/alan/tools/registry.py` (`ToolRegistry.invoke`, `ScopedTools`). |
| Permissions | `src/alan/permissions/gate.py`, `guards.py`, `queue.py`. |
| Phone tools/transport | `src/alan/tools/phone.py`, `phone_transport.py`, `phone_autonomy.py`. |
| Orchestration | `src/alan/core/orchestrator.py`, `src/alan/core/planner.py`, `src/alan/core/events.py`. |
| Model/vision | `src/alan/interfaces/model.py`, `src/alan/llm/base.py`, `cloud.py`, `local.py`, `src/alan/models/router.py`, `routing_intelligence.py`, `capability_manager.py`, `src/alan/vision/engine.py`, `src/alan/camera/manager.py`, `src/alan/tools/vision.py`. |
| Config | `src/alan/config.py`. |
| Tests | `tests/tools/test_phone.py`, `test_phone_transport.py`, `test_phone_autonomy.py`, `tests/test_ami_phase1.py`, `test_ami_phase2.py`, `tests/test_core.py`. |

## 3. Existing integration surface (implemented)

### 3.1 Runtime wiring

`IMPLEMENTED`:

- `build_gate()` creates the permission gate from the configured ceiling and
  rules and applies explicit denials (`runtime.py:501-520`).
- The shared bus is phone-aware when phone tools are enabled, so phone event
  masking is installed before the JSONL trace is attached (`:672-684`).
- `ToolRegistry` is built with that gate and bus (`:775`).
- `PhoneTools`, `PhoneTransport`, `PhoneControl`, `PhoneTaskExecutor`, and optional
  `PhoneTaskTools` are constructed at `:813-850`.
- Phone tools register only when enabled; `phone.task` registers only when
  `autonomy_enabled` is explicitly set (`:874-890`).
- `PhoneControl` honors the configured `global_pause` initial state (`:836-840`);
  defaults are `enabled=False`, `autonomy_enabled=False`, `global_pause=False`
  (`config.py:363-380`).
- `close()` stops the scheduler, calls `phone_control.kill()`, then closes tools
  and registry (`runtime.py:485-499`).

### 3.2 Effective dispatch chain

`IMPLEMENTED`:

```text
explicit phone_task plan
  -> phone.task tool
  -> ToolRegistry
  -> PermissionGate / rules / guards / confirmation
  -> ScopedTools
  -> PhoneTaskExecutor
  -> ordinary phone tools
  -> pinned ADB transport
```

Evidence:

- `phone_task` maps only to `phone.task`; comments state it is for explicit
  hand-authored plans and that no natural-language rule emits it
  (`core/orchestrator.py:119-121`, `core/planner.py:120-122`).
- Planner filtering replaces steps for tools outside `allowed_tools` with a
  deterministic refusal (`core/planner.py:130-157`).
- Orchestrator maps capabilities to registered tools, rejects unavailable tools,
  filters arguments to the declared schema, and invokes the registry with the
  main approval channel (`core/orchestrator.py:1488-1531`).
- `ScopedTools` refuses tools outside its allow-list, tools above its ceiling,
  strips `confirm`/`confirmer`, and refuses registration/unregistration
  (`tools/registry.py:72-116`, `:135-153`).
- `ToolRegistry.invoke` checks every declared capability in `spec.permissions`;
  a denial refuses the call, and a confirmation requirement is sticky
  (`tools/registry.py:404-444`).
- Gate order is `FORBIDDEN` -> rule `block` -> policy/ceiling/path checks ->
  deny-only guards -> confirmation (`permissions/gate.py:124-188`). `FORBIDDEN`
  is only `shell.run_privileged` and `permissions.elevate` (`:32-34`).
- Guards fail closed on broken predicates and can only be removed by their owner
  (`permissions/guards.py:73-85`, `:141-155`).
- Approval fingerprints bind task/capability/arguments with HMAC; only an exact
  previously approved fingerprint is remembered (`permissions/queue.py:49-64`,
  `:124-141`).

### 3.3 Autonomous executor

`IMPLEMENTED`:

- `phone.task` is `MEDIUM_RISK`, requires `phone.act`, uses
  `logging_policy="redacted"`, and has a duration-based timeout
  (`phone_autonomy.py:855-895`).
- Its provider refuses the tool when autonomy is off, killed, or paused
  (`:829-837`).
- `PhoneTaskExecutor` uses `ScopedTools` limited to observations, device state,
  and `AUTONOMOUS_ACTIONS` with a `MEDIUM_RISK` ceiling (`:299-305`).
- `run()` refuses disabled autonomy, nested tasks, invalid goals, and
  empty/invalid steps (`:316-330`).
- Each task calls `control.begin()`, observes, blocks sensitive UI and missing
  hashes, then per step checks control state, budgets, allow-list, sensitive
  arguments/packages, invokes the ordinary registry, re-observes, verifies,
  audits, and handles bounded recovery (`:342-425`).
- Results use fixed statuses with `ok`, `status`, `reason`, action counts,
  verification, pause/kill state, diagnostics, and actions (`:438-522`).

### 3.4 Verification and control

`IMPLEMENTED`:

- Observation fails closed unless display, UI hash, and screenshot hash are
  valid (`phone_autonomy.py:542-584`).
- `_verified_change()` requires before/after hash inequality (`:625-630`); if
  verification is required and no change is observed, the task fails closed
  (`:430-437`).
- Budgets: per-task actions, duration, recovery attempts, executor rate limit,
  consecutive failures, and loop detection (`:586-665`).
- Recovery is limited to device/gate/display checks and re-observation; no
  process restarts (`:667-699`).
- `PhoneControl.kill()` blocks everything, `pause()` blocks new actions while
  allowing observations, `resume()` clears both flags (`:150-211`). Mid-task kill
  becomes `CANCELLED`, mid-task pause becomes `PAUSED` (`:378-446`).
- `phone_pause()`, `phone_kill()`, `phone_resume()` are runtime methods explicitly
  not exposed as tools (`runtime.py:293-309`).

### 3.5 Vision and model reuse

`IMPLEMENTED`:

- `VisionEngine.analyze_frame(frame, prompt, mode)` is the external-frame seam
  (`vision/engine.py:180-186`); `Frame` carries `jpeg`, `size`, and `captured_at`
  (`camera/manager.py:46-57`).
- `ModelCategory.VISION` exists (`interfaces/model.py:28`) and is used by the
  vision engine with `RoutingRequest` and direct `provider.chat`
  (`vision/engine.py:307-325`).
- Generic failover, retries for transient errors, and a circuit breaker exist in
  `models/router.py:230-260`, `:415-459`, `:658-773`, `:810-829`.
- `runtime.py` builds phone tools (`:816-831`) and `VisionTools` (`:858-872`) and
  registers them separately (`:886-894`).

`MISSING` (relevant to integration):

- no phone-to-vision bridge
- `images=` is not forwarded by `router.complete()`/`stream()` (`router.py:504`,
  `:680`); vision uses pre-embedded `image_url` content parts instead
- no JSON/structured-output request in `src/`
- `VISION` is absent from AMI's category-to-capability map
  (`routing_intelligence.py:161-173`) and `supports()` is only a score
  (`router.py:271`), so a non-vision model can be selected
- `VisionConfig.timeout_seconds` and `keep_frames` are declared but unused
- `VisionConfig.prefer_model` is matched only against `provider.name`
  (`router.py:270`)
- `VISION_API_KEY/BASE_URL/MODEL` (`config.py:403-426`) are read by CUA
  (`tools/cua.py:257-266`), not by `build_router()` (`runtime.py:560-605`)
- no vision tests found

### 3.6 Redaction and events

`IMPLEMENTED`:

- Event emission redacts string fields (`core/events.py:152-165`).
- `PhoneSafeEventBus` masks `text`, `message`, `value`, `goal`, and for
  `phone.task` masks `goal`, `steps`, `session_id` (`tools/phone.py:45-89`).
- Permission requests store redacted copies and HMAC fingerprints
  (`permissions/queue.py:49-64`, `:156-169`).
- The JSONL trace writes only a fixed allow-list of safe fields
  (`core/events.py:209-257`).
- Phone/action logs use fixed vocabularies and no raw values
  (`tools/phone.py:306-334`, `tools/phone_autonomy.py:214-248`, `:756-769`).

## 4. Minimum integration points (proposed)

These are the smallest seams that keep future work inside the existing
architecture. Each is anchored to a current file.

| # | Seam | Current anchor | Proposed change |
| --- | --- | --- | --- |
| 1 | Observation metadata | `tools/phone_transport.py:351-413` | Add `captured_at`, width/height, and a correlation token to screenshot/UI-tree results. Do not change pinned ADB or display discovery. |
| 2 | Observation correlation | `tools/phone_autonomy.py:542-574` | Assert state/UI-tree/screenshot display IDs agree; fail closed otherwise. Include timestamp and dimensions in `_Observation`. |
| 3 | Vision adapter | external to `vision/` | Convert screenshot PNG to a JPEG `Frame` and call `VisionEngine.analyze_frame`. Do not modify `VisionEngine` or add a new engine. Do not use `look()`. |
| 4 | Grounding validator | new module, observation-only | Strict schema validation of candidate elements/boxes/confidence; `BLOCKED` on ambiguity, out-of-bounds, or missing metadata. No new engine or router. |
| 5 | New observation tool (if any) | `tools/phone.py:141-213`, `ToolSpec` | Register under `phone.observe` with `SAFE`/`LOW_RISK`, value-free logging, and `PhoneSafeEventBus`. Do not add `phone.locate`. |
| 6 | Action integration | `phone_autonomy.py:36-41`, `:604-623` | Grounded targets become arguments to existing `phone.tap`/`phone.swipe` via `AUTONOMOUS_ACTIONS` and `ScopedTools`. Keep argument validation and sensitive checks. |
| 7 | Model capability (only if needed) | `models/routing_intelligence.py:161-173`, `models/router.py:212-280` | A narrowly tested VISION hard-filter/fallback fix, not a second router. Reuse generic failover and circuit breaker. |
| 8 | Config | `config.py:363-426` | Add only observation/grounding settings with safe defaults. Do not change phone enable/autonomy defaults or pinned serial. |
| 9 | Runtime registration | `runtime.py:813-894` | Register any new observation tool beside existing phone tools; keep autonomy gating and `PhoneControl` methods unchanged. |

`RISK`: seam 5 must not become a back door around `ScopedTools`. Any new tool has
to pass the same `ToolRegistry` -> gate path, and autonomy must reach it only
through `PhoneTaskExecutor`'s allowlist.

## 5. Recommended data flow

`PROPOSED`:

```text
explicit phone.task plan
  -> ToolRegistry -> PermissionGate/rules/guards -> ScopedTools
  -> PhoneTaskExecutor.run()
     -> control.begin()
     -> observations (state + ui_tree + screenshot) with correlation/dimensions
     -> sensitive-screen fail-closed check
     -> target resolution:
          structural elements first
          else PNG -> JPEG Frame -> VisionEngine.analyze_frame
             -> strict validator (bounds, confidence, ambiguity)
     -> coordinate validation
     -> existing phone.tap / phone.swipe via ScopedTools -> gate -> pinned ADB
     -> re-observe -> hash-change verification -> fixed-vocabulary audit
     -> result with status/reason
```

Notes:

- The outer shell is `IMPLEMENTED`; only the resolution/validation nodes are
  `PROPOSED`.
- Vision must never bypass the gate or write directly to the transport.
- No raw screenshot, model response, goal, or typed text in logs/events.

## 6. Risks and unresolved questions

| Risk / question | Evidence | Needed before later phases |
| --- | --- | --- |
| Screenshot is PNG, vision encoder is JPEG | `phone_transport.py:375`; `vision/engine.py:352-356` | Decide and test PNG→JPEG conversion. |
| No display dimensions | `phone_transport.py:371-413` | Add dimensions or grounding cannot validate coordinates. |
| Display IDs not cross-checked | `phone_autonomy.py:545-567` | Add the assertion and a test. |
| Timestamp only in filename | `phone_transport.py:366`; `_Observation` `:251-258` | Add a returned timestamp/correlation token. |
| Hash false positives on animation | `phone_autonomy.py:565`, `:812-818` | Consider region-aware or structural hashes. |
| Non-vision model may be selected | `router.py:271`; `routing_intelligence.py:161-173` | Add VISION hard-filter and fallback test. |
| `prefer_model` semantics | `config.py:425`; `router.py:270` | Clarify whether it is a provider name or model id; fix if needed. |
| `VISION_*` settings unused by router | `config.py:403-426`; `runtime.py:560-605` | Decide whether to wire or remove them from the vision plan. |
| `images=` path unused and un-forwarded | `router.py:504`, `:680`; `interfaces/model.py:49-62` | Decide whether to keep content-part path as canonical. |
| CUA grounding is separate | `tools/cua.py:54-68` | Confirm it is out of scope for phone. |
| No vision tests | searched repository | Add the tests in section 7 before merging any change. |
| Uncommitted work | pre-existing modified/untracked files | Preserve all unrelated changes; commit Phase 2/3A work separately with operator approval. |

## 7. Required tests (proposed, not run)

1. Screenshot metadata: PNG format, display ID, timestamp, dimensions, and
   invalid-image error category.
2. Correlation: mismatched display IDs block grounding; missing dimensions block
   grounding.
3. Vision adapter: PNG converted to JPEG `Frame`; `analyze_frame` called with a
   mocked provider; no camera `capture_frame`; no second transport.
4. Router: with no vision-capable provider, fail with a fixed safe reason; after
   any VISION filter fix, never select a non-vision provider.
5. Validator: strict schema accepts valid candidates; rejects malformed JSON,
   missing fields, out-of-range bounds, ambiguous matches, and low confidence.
6. Sensitive screen/package still blocks before any action
   (`tests/tools/test_phone_autonomy.py:309-332`).
7. Grounded actions still pass `ScopedTools` -> `ToolRegistry` -> gate and still
   require before/after hash verification
   (`tests/tools/test_phone_autonomy.py:222-256`).
8. `phone.locate` absent; `phone.text`, `phone.home`, `phone.key(HOME)` blocked
   (`tests/tools/test_phone.py:110-112`, `tests/tools/test_phone_autonomy.py:334-349`).
9. Pause/kill/resume behavior unchanged
   (`tests/tools/test_phone_autonomy.py:260-307`).
10. Logs/events contain no raw goal, typed text, message content, raw model
    response, or sensitive matched text
    (`tests/tools/test_phone.py:180-187`, `tests/tools/test_phone_autonomy.py:495-521`).
11. `phone.task` has no natural-language planner rule
    (`core/orchestrator.py:119-121`, `core/planner.py:120-122`).
12. No device-switch, display-`0`, or physical-display fallback argument accepted
    (`tools/phone.py:285-292`).

## 8. Implementation order: Phase 3B -> 3D

### Phase 3B — Observation bridge (proposed)

- Add observation metadata and correlation (seams 1-2).
- Add the PNG→JPEG `Frame` adapter and vision description path (seam 3).
- Add the strict validator skeleton with tests (seam 4).
- Keep vision read-only/observation-only; no new actions.
- Do not change `VisionEngine`, `ModelRouter`, or the transport.

**Exit criteria**: screenshots are describable with verified display/timestamp/
dimensions; malformed vision output is rejected; no device action added.

### Phase 3C — Grounding (proposed)

- Implement structural element extraction and two-channel candidate resolution
  (seams 1, 4).
- Add coordinate validation against display dimensions.
- Use vision only to disambiguate structural gaps.
- Emit grounding candidates, not actions.

**Exit criteria**: ambiguous/missing/out-of-bounds cases return `BLOCKED`;
grounded candidates are deterministic and value-free in logs.

### Phase 3D — Bounded action integration (proposed)

- Feed resolved candidates into existing `phone.tap`/`phone.swipe` arguments via
  `AUTONOMOUS_ACTIONS`, `ScopedTools`, `ToolRegistry`, and gate (seam 6).
- Keep existing verification, budgets, recovery, pause/kill/resume, and redaction.
- Apply any narrowly tested VISION capability fix only if evidence requires it
  (seam 7).

**Exit criteria**: all tests in section 7 pass; blocked capabilities remain
blocked; no natural-language planner rule; gate unchanged.

## 9. Constraints to preserve throughout

`CONSTRAINT`:

- `phone.text` unavailable to autonomy; HOME/`KEYCODE_HOME` unavailable;
  `phone.key` allows only `BACK` (`phone_autonomy.py:33-38`, `:618-619`).
- `phone.locate` deferred/absent (`phone.py:141-213`, `test_phone.py:110-112`).
- No messaging, posting, purchases, financial, account, or external
  communication from the phone path.
- Sensitive screens/packages fail closed (`phone_autonomy.py:73-98`, `:729-744`).
- No permission elevation; `FORBIDDEN` stays as in `permissions/gate.py:32-34`.
- No physical-display fallback; display `0` discarded; virtual display required
  (`phone_transport.py:297-329`, `config.py:369`).
- No device switching; serial pinned (`config.py:382-385`, `:958-961`).
- No autonomous installs or settings changes (`phone_autonomy.py:73-89`,
  `:618-623`).
- No change to `scripts/phone-gate.ps1`; no autonomy enablement; no new engine,
  router, transport, permission system, event bus, or executor.

## 10. Phase 3A completion checklist

- [x] Audited vision architecture, camera manager, and vision tools.
- [x] Audited phone observation (screenshot, UI tree, correlation, dimensions).
- [x] Audited model routing/client architecture.
- [x] Audited permission/execution pipeline.
- [x] Distinguished implemented vs missing vs proposed for each area.
- [x] Identified reusable interfaces and minimum integration points.
- [x] Documented recommended data flow, risks, required tests, and 3B-3D order.
- [x] Created only the three requested Markdown deliverables.
- [x] No source files modified; no tests run; no physical-device actions.

## 11. Conclusion

Alan already has the architecture needed to host Phase 3: a pinned hidden-display
phone transport, an observation/verification loop inside `PhoneTaskExecutor`, a
tool registry with permissions and scoped views, and a single vision engine with
a `VISION` routing category and generic failover.

The missing pieces are narrow: observation metadata/correlation, a screenshot to
`Frame` adapter, strict grounding validation, and coordinate validation. These
should be added as adapters and observation data in Phase 3B-3D, with every
decision routed through the existing gate and executor, and with all listed
constraints preserved. Phase 3A made no source changes and performed no device
actions.
