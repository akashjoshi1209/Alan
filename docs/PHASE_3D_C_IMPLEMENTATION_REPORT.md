# Phase 3D-C Implementation Report — Collector-to-Executor Observation Pipeline

## Scope

Phase 3D-C integrated the source-only Phase 3D-B Android display collector into
Alan's existing phone observation, grounding, and bounded executor pipeline.

The required pipeline is now:

`Android Display Collector → PhoneTransport → Collector Payload Validator → ObservationBundle → GroundingResolver → Existing PhoneTaskExecutor`

This phase stopped at source integration and mocked verification. It did not
compile, install, or run the Android collector, did not touch a device, and did
not enable autonomy.

## Architecture audit

The audit confirmed these existing seams and reused them unchanged in kind:

- `PhoneTools` exposes gated phone tools and already owns a single
  `PhoneTransport` instance.
- `PhoneTransport` was the only ADB boundary; the collector intake was added as
  an in-memory method on that same object, not as a second transport.
- `phone_display_collector.validate_payload()` already produced
  `ValidatedCollectorPayload` with fail-closed rejection categories and
  `to_observation_bundle()`.
- `phone_grounding.GroundingResolver.resolve()` already enforced correlation,
  display association, freshness, geometry, uniqueness, and sensitive-UI rules.
- `PhoneTaskExecutor` already owned action allowlisting, permission-gate
  invocation, budgets, pause/kill controls, before/after observation, and
  `_verified_change()`.
- `runtime.build_runtime()` constructs `PhoneTools`, `PhoneTransport`, and
  `PhoneTaskExecutor` in one place, so the collector transport could be passed
  by identity.

No duplicate transport, observation, grounding, vision, router, or permission
system was introduced. No ADB path was added to the collector seam.

## Integration design

### 1. Payload intake — `src/alan/tools/phone_transport.py`

- Added `submit_collector_payload(raw)`:
  - accepts `dict`, `str`, or `bytes`;
  - delegates all validation to `validate_payload()`;
  - raises `DisplayCollectorError(association_conflict)` for a conflicted
    association instead of admitting it as diagnostic evidence;
  - enqueues only validated payloads under a lock.
- Added `take_collector_payload()`:
  - returns the oldest queued payload;
  - returns `None` when no collector payload exists;
  - consumes exactly one payload per observation cycle.
- Added a small four-payload queue ceiling. A backlog is rejected with the
  existing fixed `payload_too_large` category instead of replaying stale UI
  state later.

### 2. Dict size enforcement — `src/alan/tools/phone_display_collector.py`

`_coerce_payload()` now serializes in-memory dicts before applying
`MAX_PAYLOAD_BYTES`. Previously the size gate applied only to string/bytes wire
input, so an oversized dict could bypass it.

### 3. Authoritative observation — `src/alan/tools/phone_autonomy.py`

`PhoneTaskExecutor` gained an optional `collector_transport` keyword and a
single `GroundingResolver` instance. When a collector transport is supplied:

- `_observe()` takes one payload before acting.
- Missing, non-actionable, malformed-correlation, or non-positive-display
  payloads produce `BLOCKED / observation_unavailable` before any phone tool is
  called.
- The collector correlation ID becomes the cycle ID for `phone.state`,
  `phone.ui_tree`, and `phone.screenshot`.
- The collector display ID and dimensions are authoritative; shell
  observations must agree or the cycle fails with `observation_mismatch`.
- Screenshot bytes are read from the correlated shell capture only after size
  checks, then supplied to `ValidatedCollectorPayload.to_observation_bundle()`.
- Shell `phone.ui_tree` remains only for independent sensitive-window screening
  and change hashes; it never supplies actionable hierarchy or coordinates.
- The legacy shell-only observation path remains intact when no collector
  transport is supplied.

### 4. Grounding gate — `src/alan/tools/phone_autonomy.py`

Added `_ground_step()` before each allowlisted action:

- coordinate actions (`phone.tap`, `phone.swipe`) must have integer coordinates;
- all coordinates must lie inside the verified display dimensions;
- a hierarchy element containing the first coordinate supplies the identity
  text passed to the existing `GroundingResolver`;
- the resolver must return exactly `VALIDATED` with real bounds;
- all action coordinates must lie inside those validated bounds;
- ambiguous, unverified, mismatched, or failed grounding produces
  `BLOCKED / observation_unavailable`, not a caller-visible geometry fallback.

Vision is not part of this gate. Phase 3D-A explicit `VISION` policy is
unchanged; vision may not override association failure, manufacture verified
metadata, or add a text-only fallback.

### 5. Runtime wiring — `src/alan/runtime.py`

`build_runtime()` now passes the exact `PhoneTools.transport` instance as
`collector_transport=` to `PhoneTaskExecutor`. No new object is constructed and
no global state is introduced.

## Data flow

1. The Phase 3D-B collector contract emits a versioned JSON/dict payload.
2. `PhoneTransport.submit_collector_payload()` validates and queues it.
3. Before an action, `PhoneTaskExecutor._observe()` consumes one payload and
   fails closed if it is absent or not actionable.
4. Shell state, UI tree, and screenshot are captured with the collector
   correlation ID in a single bounded window.
5. Collector and shell display IDs, correlation IDs, timestamps, and dimensions
   must agree; collector hierarchy is authoritative.
6. `ValidatedCollectorPayload.to_observation_bundle()` produces the existing
   `ObservationBundle`.
7. `GroundingResolver.resolve()` must return a single `VALIDATED` candidate
   containing the action coordinates.
8. Permission gate, action allowlist, budgets, and existing executor controls
   run unchanged, then the action executes.
9. A fresh correlated payload is consumed after the action;
   `_verified_change()` rejects a missing, stale, or mismatched observation and
   blocks the next action.

## Association enforcement

- Association must be `VERIFIED` with a positive `associated_display_id`.
- The associated display, hierarchy display, and shell observation displays
  must match the target display.
- Correlation IDs must match across collector, state, UI tree, and screenshot.
- Capture timestamps must be timezone-aware, fresh, and within the bounded
  observation window.
- Width/height must be positive and consistent between collector and screenshot.
- Bounds and hierarchy shape are validated by the Phase 3D-B validator.
- Sensitive-screen and sensitive-UI checks remain blocking.
- Conflicting IDs, invalid correlation shape, stale timestamps, invalid
  dimensions, malformed hierarchy, oversized payloads, wrong protocol, and
  password/sensitive screens are rejected with fixed categories.
- Unverified or unsupported observations remain diagnostic-only, expose no
  actionable bounds or centers, and produce zero phone tool calls.
- There is no shell `uiautomator dump` fallback marked verified.

## Grounding integration

The executor uses `GroundingResolver` as the sole grounding authority:

- one verified match → `VALIDATED`, coordinates allowed only inside its bounds;
- multiple matches → blocked as `observation_unavailable`;
- no match or unverified association → blocked;
- coordinates outside the verified display → `invalid_argument`;
- coordinates outside the verified element bounds → `observation_unavailable`.

No text-only `VISION` candidate, fabricated center, or computed coordinate can
satisfy this gate.

## Executor safety integration

- `AUTONOMOUS_ACTIONS` remains exactly:
  `phone.tap`, `phone.swipe`, `phone.open_app`, `phone.back`, `phone.key`.
- `phone.text`, `phone.home`, non-BACK keys, and `phone.locate` remain
  unavailable.
- Submitting a collector payload is not exposed as an autonomous action.
- Existing `PermissionGate`, `ToolRegistry`, rate/budget/loop checks, pause/kill
  control, event logging, and `_verified_change()` behavior were preserved.
- No device action can run from an unverified, stale, mismatched, or missing
  collector observation.

## Files changed

### Production

- `src/alan/tools/phone_display_collector.py` — dict payload size enforcement.
- `src/alan/tools/phone_transport.py` — validated collector intake queue and
  bounded fail-closed consumption.
- `src/alan/tools/phone_autonomy.py` — optional collector transport,
  authoritative collector observation, grounding gate, and preserved safety
  controls.
- `src/alan/runtime.py` — single line of semantic wiring to pass the existing
  transport instance into the executor.

### Tests and documentation

- `tests/test_phase_3d_c_collector_pipeline.py` — new 27-case mocked suite.
- `docs/PHASE_3D_C_IMPLEMENTATION_REPORT.md` — this report.

## Test results

All commands ran from `C:\work\Alan` with `$env:PYTHONPATH='src'`.

### RED baseline

`python -m pytest tests/test_phase_3d_c_collector_pipeline.py -q`

Result: `27 failed in 0.94s`.

All 27 failures were at harness construction:
`TypeError: PhoneTaskExecutor.__init__() got an unexpected keyword argument 'collector_transport'`.
This confirmed the first missing production seam before implementation.

### GREEN verification

| Command | Result |
| --- | --- |
| `python -m compileall -q src/alan` | exit `0`, no output |
| `python -m pytest tests/test_phase_3d_c_collector_pipeline.py -q` | `27 passed in 0.53s` |
| `python -m pytest tests/test_phase_3d_a_vision.py -q` | `26 passed, 3 subtests passed in 0.47s` |
| `python -m pytest tests/test_phase_3d_b_display_collector.py tests/tools/test_phone_display_collector.py -q` | `40 passed in 0.46s` |
| `python -m pytest tests/tools/test_phone_transport.py tests/tools/test_phone_grounding.py tests/tools/test_phone_autonomy.py tests/tools/test_phone.py -q` | `117 passed in 1.52s` |
| Combined final run of all eight files above | `210 passed, 3 subtests passed in 1.79s` |

The 40 Phase 3D-B cases are 20 unique cases executed twice because the root
re-export test module and `tests/tools/test_phone_display_collector.py` both
collect the same cases. This duplication is intentional and unchanged.

### Coverage highlights

The 27 new tests cover the complete valid pipeline, successful two-correlation
post-action verification, multiple displays/windows, wrong target display,
conflicting hierarchy display, conflicting correlation, missing association
metadata, invalid correlation shape, stale timestamps, invalid dimensions,
malformed hierarchy, oversized payload, wrong protocol, sensitive-screen
blocking, unsupported collector, unverified diagnostics-only data, ambiguous
grounding, out-of-display and out-of-element coordinates, missing/unavailable
collector with no shell fallback, missing post-action payload, post-action
display mismatch, sensitive shell UI, autonomy-disabled startup, action
allowlist stability, unavailable `phone.text`/HOME/non-BACK keys, and collector
submission not being an action.

## Limitations

- This is source-only integration with mocked transports. It does not prove that
  a real Android device reports trustworthy accessibility-window metadata for
  the hidden display.
- The collector queue is process-local and has no IPC/network ingestion; this
  phase defines the in-process seam only.
- The full `tests/test_core.py` suite was not a Phase 3D-C gate in this pass.
  The previously observed explicit-only `VISION` failure is unchanged by this
  work.
- No physical display association, real screenshot dimensions, or real action
  verification was observed.

## Physical validation requirements for later approval

A separate, explicitly approved phase must:

- compile and install the Phase 3D-B collector only after approval;
- invoke ADB only with `-s QCAENF75C65P8SPB` and no other serial;
- confirm real accessibility-window metadata identifies the hidden virtual
  display and the focused window;
- capture two correlated observations around a harmless test action;
- confirm collector hierarchy, dimensions, and hashes are authoritative;
- confirm unverified/conflicting payloads and sensitive screens produce zero
  actions;
- confirm no shell hierarchy is promoted to verified;
- leave `autonomy_enabled=false` until an explicit operator decision.

If reliable metadata cannot be obtained, report the blocker instead of
inventing a physical-display `0` fallback or fabricated association.

## Git state and boundary confirmation

- Branch: `python-core`.
- HEAD: `4d97325 feat(multica): integrate multica agent management into Alan`.
- Baseline status snapshot SHA-256:
  `9A6D1AFD48FB3D6B23BDA25CDD056B9C88DB406431BE5E73190D3EC590620B7D`.
- Baseline diffstat snapshot SHA-256:
  `745837A16C0E558FAF275AFCD50AD75724E189BC6A58D84E36978C1DAD7BC147`.
- Final tracked diffstat: `74 files changed, 11400 insertions(+), 5066 deletions(-)`.
  Against the baseline, the only tracked-file change is `src/alan/runtime.py`
  with eight added lines for the collector transport wiring. The other edited
  files were already untracked from earlier phases or are new in this phase, so
  they are not represented in `git diff --stat`.
- Final status snapshot SHA-256:
  `6AE9A41F2DBB7FA1089BF634D7393853AEFEE112C2658467B0E2F09D0DB04CE8`.
- Staged diff: empty.
- No worktree, commit, push, merge, reset, or revert was performed.

No-device confirmation:

- No ADB command was executed.
- No APK was built, installed, instrumented, or run.
- No accessibility setting, permission, app, display, PhoneBox, or Iriun state
  was changed.
- No physical-device screenshot, tap, swipe, key, or app action was performed.

Autonomy-disabled confirmation:

- `config/settings.toml` contains no `autonomy_enabled` entry.
- `src/alan/config.py` defaults `autonomy_enabled` to `False`.
- Runtime check printed: `autonomy_enabled = False`.
- No action type, gate setting, or runtime wiring enables autonomy.
