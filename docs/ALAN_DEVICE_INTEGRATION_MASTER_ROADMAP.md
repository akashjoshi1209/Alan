# Alan Device Integration Master Roadmap

Date: 2026-11-22  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Pinned device: `QCAENF75C65P8SPB`  
Expected model: `CPH1938`

This is the single progress and boundary document for Alan's Android hidden-display
integration. It records source/mocked status only where that is what exists;
physical results are recorded only after an authorized physical run.

## Status values

- `COMPLETE` — all acceptance criteria verified, including required physical validation.
- `SOURCE_COMPLETE` — implementation and source tests complete; physical validation pending.
- `BLOCKED` — cannot safely proceed without approval or because a prerequisite failed.
- `PARTIAL` — some criteria passed, others remain outstanding.
- `NOT_STARTED` — phase not begun.

A phase is never marked `COMPLETE` without required physical validation.

## Governing constraints

1. The only authorized handset is `QCAENF75C65P8SPB`. Every future ADB command
   must explicitly include `-s QCAENF75C65P8SPB`.
2. `PhoneTransport` is the only ADB boundary. No second transport, no network
   bridge, and no arbitrary shell execution.
3. A positive scrcpy virtual display must be discovered at call time. Physical
   display `0` is never a fallback and display IDs are never assumed constant.
4. The collector hierarchy is authoritative. Shell `uiautomator dump` output is
   non-authoritative only and must never be promoted to `VERIFIED`.
5. `autonomy_enabled` remains `False`. `PhoneSettings.collector_bridge_enabled`
   remains `False` unless a specific approved test requires a temporary,
   controlled change. Restore the original configuration afterward.
6. `AUTONOMOUS_ACTIONS` remains exactly:
   `phone.tap`, `phone.swipe`, `phone.open_app`, `phone.back`, `phone.key`.
   `phone.text`, `phone.home`, non-BACK keys, and `phone.locate` remain
   unavailable.
7. No messaging, social, payment, purchase, account, credential-entry,
   settings-change, permission-elevation, app-install, or arbitrary-shell
   capability is added.
8. `scripts/phone-gate.ps1` is the single gate preparer. It is not rewritten,
   bypassed, or treated as a source-audit test step. Gate status was
   preauthorized and read-only; gate open/close remain outside the authorized
   scope.
9. If reliable association cannot be established in approved physical
   validation, stop and document the blocker. Do not invent a workaround.
10. PhoneBox and Iriun configurations are preserved unless a specific phase and
    operation are approved.

## Phase status

| Stage | Scope | Status | Evidence | Notes |
| --- | --- | --- | --- | --- |
| Earlier device phases | Gate/transport/observation groundwork | SOURCE_COMPLETE | Existing phone tool and transport suites | Earlier physical reports are not 3D-E evidence |
| Phase 3C.1 | Display association and grounded-evidence diagnosis | SOURCE_COMPLETE | `docs/PHASE_3C_1_DISPLAY_ASSOCIATION_REPORT.md` | Physical association still unverified |
| Phase 3D-A | Vision policy cannot override association failure | SOURCE_COMPLETE | `tests/test_phase_3d_a_vision.py` | Mocked verification only |
| Phase 3D-B | Android display collector source contract | SOURCE_COMPLETE | `docs/PHASE_3D_B_IMPLEMENTATION_REPORT.md`, `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md` | Final APKs rebuilt offline and installed; hashes recorded in 3D-E addendum |
| Phase 3D-C | Collector → transport → validator → executor pipeline | SOURCE_COMPLETE | `docs/PHASE_3D_C_IMPLEMENTATION_REPORT.md` | Mocked verification only |
| Phase 3D-D | ADB-mediated collector bridge and source-only Android scaffolding | SOURCE_COMPLETE | `docs/PHASE_3D_D_TRANSPORT_BRIDGE_REPORT.md` | Mocked verification plus one physical correlated payload; no actionable geometry |
| Phase 3D-E | Physical collector validation on the pinned device | BLOCKED | `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md` | Root cause established: the dynamically discovered hidden display (11 earlier, 12 in the latest run) has no accessibility-visible window/content (`NO_TARGET_WINDOWS`, `mHasContent=false`); authorization forbids launching one; no `VERIFIED` payload |
| Phase 3D-F | End-to-end phone operation validation | BLOCKED | `docs/PHASE_3D_F_END_TO_END_PHONE_VALIDATION_REPORT.md` | Depends on 3D-E; no physical allowlisted action performed |
| Phase 4 | Iriun/webcam integration | PARTIAL | `docs/PHASE_4_IRIUN_INTEGRATION_REPORT.md` | Source gaps closed; one bounded physical frame captured; stable Iriun identity and active VISION delivery unverified |
| Phase 5 | PhoneBox integration | BLOCKED | `docs/PHASE_5_PHONEBOX_INTEGRATION_REPORT.md` | No authoritative protocol/adapter; Phase 3D-E blocked |
| Phase 6 | 24/7 reliability, monitoring, and recovery | BLOCKED | `docs/PHASE_6_RELIABILITY_REPORT.md` | Additional reliability tests and closed-transport guard added; physical soak ladder not started |

## What is verified today

- `PhoneTransport` builds every ADB argv from the pinned serial with
  `shell=False`.
- Virtual display discovery is dynamic, positive, and fails closed on missing or
  ambiguous scrcpy displays.
- Collector payloads are validated before entering a bounded four-item queue.
- Collector correlation, display, timestamp, dimensions, association, and
  hierarchy must agree with shell observations before any action is grounded.
- `GroundingResolver` is the sole grounding authority; one `VALIDATED` candidate
  is required and coordinates must lie inside its real bounds.
- The executor consumes one queued payload before and one after an allowlisted
  action. Missing or unverified evidence blocks the action.
- The Phase 3D-D bridge can mint a correlation ID, discover a display, invoke a
  fixed instrumentation argv, parse a bounded sentinel JSON payload, reject the
  full fail-closed matrix, and return only a four-key status projection.
- The Android module builds locally with the pinned official Gradle 8.7 wrapper,
  manifest, and instrumentation scaffolding that reuses the Phase 3D-B collector
  source. See `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md` for hashes and AAPT checks.
- Phase 3D-E source audits confirmed the Android collector trusts observed
  window/display identity, not the caller-supplied target ID; bounds and metrics
  are bound to the observed display; and missing/conflicting/inaccessible paths
  fail closed.
- Phase 3D-E Python audit confirmed that only `VERIFIED` association yields
  actionable geometry, shell hierarchy is diagnostic-only, and safety defaults
  are unchanged.
- Gradle/wrapper/manifest/dependency configuration is locally build-validated,
  with SDK discovery through environment variables.

Historical mocked baseline, valid before the 09:52:43 concurrent `runtime.py`
change: `compileall` exit `0`; combined source/mocked suite `499 passed, 130
subtests passed in 13.16s`. Fresh verification after that external change
returned `10 failed, 489 passed, 130 subtests passed in 12.88s`, classified
`NEW_REGRESSION` and left unfixed because the concurrent work is outside this
execution's scope. The earlier Phase 3D baseline was `213 passed, 24 subtests
passed in 2.40s`, and the earlier combined reliability run was `419 passed, 106
subtests passed in 12.35s`. Details are in
`docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`,
`docs/PHASE_3D_D_TRANSPORT_BRIDGE_REPORT.md`,
`docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md`,
`docs/PHASE_4_IRIUN_INTEGRATION_REPORT.md`,
`docs/PHASE_6_RELIABILITY_REPORT.md`, and
`C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseG_combined_tests.log`.
Mocked coverage is not physical evidence. A full local-suite attempt was
environment-limited by the absent `PySide6-Essentials==6.8.3` dependency:
unfiltered collection stopped on three GUI modules, and with those excluded the
result was `2 failed, 2092 passed, 287 subtests passed in 273.48s`. Both failures
were the same missing PySide6 import and are classified `ENVIRONMENT_FAILURE`,
not `NEW_REGRESSION`. No dependency was installed or changed. That result also
predates the concurrent `runtime.py` change and is not a current green baseline.

## What is not verified today

- Collector and androidTest APKs were built locally with the pinned official
  Gradle 8.7 wrapper and hashed in `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`.
  No APK was installed.
- No instrumentation has been run.
- Read-only pinned ADB preflight succeeded and identity matched
  `QCAENF75C65P8SPB` / `CPH1938` / Android 11.
- No positive hidden virtual display exists: `dumpsys display` shows only
  `Built-in Screen` / display `0`, and the gate reports
  `hidden-display=` / `scrcpy-process=False`.
- No hidden-display association has been demonstrated physically.
- No correlated screenshot and collector observation pair has been captured.
- Gate `-Action status` was run read-only and reported identity match,
  `hidden-display=`, `scrcpy-process=False`, `phonebox-agent(8765)=True`, and
  `iriun=True`. Gate open/close were not run.
- No permission, accessibility, PhoneBox, Iriun, or display setting was changed.
- No physical action has been executed from the collector pipeline.
- PhoneBox source audit is complete: no authoritative in-repo protocol, command
  schema, adapter, or config exists; no adapter was added.
- Phase 4 source gating and cleanup gaps were closed, and one bounded physical
  camera frame was captured and released without changing Iriun. The device was
  identified only as `DSHOW` at index `2`, so stable Iriun identity and
  end-to-end model delivery remain unverified.
- Phase 6 source hardening added an idempotent runtime close path with retained
  bus unsubscribers, a read-only reliability snapshot, observable phone/collector
  and scheduler counters, and an explicit supervisor restart cap with
  stable-health clearing semantics: one momentary healthy poll no longer resets
  `restart_streak`. Mocked tests pass; no physical soak was run.
- No 1h/4h/8h soak ladder, integrated recovery exercise, or daemon/supervisor
  physical restart-storm validation has been performed.

## Blocked next step: Phase 3D-E

Current status (later authorized execution): positive virtual display `11` was
dynamically discovered, the gate was opened/closed through the protected script,
both rebuilt APKs were installed, and the unmodified transport received a
correlated physical payload. The payload was `NO_TARGET_WINDOWS` /
`UNAVAILABLE`, so no `VERIFIED` geometry was obtained. The phase remains
**BLOCKED** / `COLLECTOR_FAILURE`. Details are in the final addendum of
`docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md`.

Historical baseline, retained for evidence:

> Phase 3D-E read-only preflight completed with matching device identity, but no
> positive hidden virtual display was found. Physical collector validation is
> therefore blocked. The build prerequisite was later resolved locally with the
> official Gradle 8.7 wrapper; no APK was installed. Details are in
> `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md` and
> `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md`.
>
> Install, instrumentation, screenshot capture, negative cases, and gate
> open/close were not attempted. Gate open/close remain outside the authorized
> scope.

The sequence is:

1. Confirm the repo state and record the approval scope.
2. Confirm the physical device serial and model with pinned ADB commands.
3. Discover the hidden display dynamically and stop on ambiguity.
4. Check gate state only with the documented command:
   `powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status`.
   Open/close are separate approval-controlled operations and are not requested.
5. Use the locally built, hashed collector and androidTest APKs from the
   official Gradle 8.7 build; do not substitute artifacts, and install only after
   a positive hidden display and an explicit approval scope exist.
6. Install only to `QCAENF75C65P8SPB` and stop on serial or model mismatch.
7. Run the fixed instrumentation argv from the report, using a dynamically
   discovered positive display ID and a Python-minted `obs_` correlation ID.
8. Validate the sentinel payload through the existing validator and executor
   intake. Do not promote shell hierarchy to verified evidence.
9. Capture correlated display-scoped evidence only if an independently verifiable
   path exists; otherwise stop and document the blocker.
10. Record physical evidence, including display ID, protocol version, association
    status, freshness, and rejection categories observed.
11. Stop if association is missing, ambiguous, stale, or conflicting. Do not
    proceed to 3D-F.

## Gate commands (documentation only)

These commands are recorded for boundary clarity. In Phase 3D-E, only status was
run:

```text
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action open
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action close
```

`-Action status` was run read-only and did not change gate state. Open and close
were not run and remain outside the authorized scope.

## Reports

Present:

- `docs/PHASE_3C_1_DISPLAY_ASSOCIATION_REPORT.md`
- `docs/PHASE_3D_B_IMPLEMENTATION_REPORT.md`
- `docs/PHASE_3D_C_IMPLEMENTATION_REPORT.md`
- `docs/PHASE_3D_D_TRANSPORT_BRIDGE_REPORT.md`
- `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md`
- `docs/PHASE_3D_F_END_TO_END_PHONE_VALIDATION_REPORT.md`
- `docs/PHASE_4_IRIUN_INTEGRATION_REPORT.md`
- `docs/PHASE_5_PHONEBOX_INTEGRATION_REPORT.md`
- `docs/PHASE_6_RELIABILITY_REPORT.md`
- `docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md`
- `docs/ALAN_DEVICE_INTEGRATION_FINAL_REPORT.md`

## Repository protection status

At the final checkpoint:

- branch remained `python-core` and HEAD remained `4d97325`;
- nothing was staged, committed, pushed, merged, reset, reverted, or rewritten,
  and no worktree was created;
- no unrelated dirty working-tree file was overwritten or deleted;
- pinned read-only ADB preflight, gate `-Action status`, and the authorized
  official Gradle 8.7 build were performed;
- no install, instrumentation, permission, display, PhoneBox, or Iriun operation
  occurred;
- `scripts/phone-gate.ps1` was not changed; only `-Action status` was executed;
- `config/settings.toml` contains no `[phone]` override and no autonomy or
  bridge override;
- the bounded camera probe released its device, and no execution-owned process
  remains;
- PhoneBox and Iriun were already running at baseline and remain operational.

All device-integration work remains uncommitted in the working tree. Final
details are in `docs/ALAN_DEVICE_INTEGRATION_FINAL_REPORT.md`.

## Addendum — 2026-11-23 root-cause investigation

The phase ledger row above now records the refined 3D-E root cause. The
"Repository protection status" section above remains accurate for the earlier
final checkpoint; this addendum records the newer, separately authorized work.

- Authorized operations in this investigation were gate `open`/`status`/`close`,
  serial-pinned collector instrumentation, and non-interactive validation. No
  app launch, tap, swipe, key event, install, permission/settings change,
  PhoneBox/Iriun change, or device command outside the gate was performed.
- Gate SHA and gate-test SHA still match the authoritative values; the repository
  remained on branch `python-core`, HEAD `4d97325`, with `259` dirty paths,
  `staged=0`, and `git diff --cached --quiet` exit `0`. No reset, clean, revert,
  stage, commit, worktree, or branch change occurred.
- Phase 3D-E root cause: the dynamically discovered hidden display (`12` in this
  run) had no accessibility-visible window/content (`NO_TARGET_WINDOWS`,
  `mHasContent=false`, zero WindowManager/activity references). The Android
  collector and Python downstream layers behaved correctly and fail closed.
  Creating target content would require a prohibited app launch/phone action, so
  this is an authorization/content blocker rather than a repairable collector
  defect. No `VERIFIED` payload was obtained.
- Secondary defect recorded, not fixed: negative `window_type` from display `0`
  can make `describeWindow()` emit a diagnostic payload that Python rejects as
  malformed. It does not affect target association.
- Phase ledger after this investigation is unchanged in status but refined in
  evidence: `3D-E BLOCKED (NO_TARGET_CONTENT / AUTHORIZATION_BLOCKED)`,
  `3D-F BLOCKED`, `Phase 4 PARTIAL`, `Phase 5 BLOCKED`, `Phase 6 BLOCKED`.
  No physical integration phase is `COMPLETE`; the 1h/4h/8h soak ladder is not
  started. Gate cleanup and focused tests passed (gate Pester `36/36`;
  collector/transport pytest `76 passed, 24 subtests passed`).
