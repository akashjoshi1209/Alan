# Alan Autonomous Execution Log

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
HEAD: `4d9732598e4bcbe264067a0dd5a0d4321752c562`  
Pinned device: OPPO A9 2020 / `CPH1938` / Android 11 / `QCAENF75C65P8SPB`

This log records the later authorized execution only. Earlier reports remain the
historical evidence for prior sessions.

## A. Baseline and preservation

- Verified branch `python-core` and HEAD `4d9732598e4bcbe264067a0dd5a0d4321752c562`.
- Verified no staged changes at baseline and at final check.
- Preserved all pre-existing modified, deleted, and untracked work. No reset,
  clean, stage, unstage, revert, commit, push, merge, branch switch, history
  rewrite, or worktree creation was performed.
- Final `git status --porcelain`: `status_lines=259 modified=48 deleted=28
  untracked=183 staged=0`; `git diff --cached --quiet` exit `0`.

## B. Protected gate and device lifecycle

- Authoritative gate SHA-256 matched:
  `F8EB6363DE56373EE346FE093230D9B6D990D5244578C2AA447F39AD50612E0A`.
- Focused gate test SHA-256 matched:
  `D7139A571DA4392092DA56CF8E9814C02639557427C59517E7B00D6DB5C7213F`.
- `scripts\phone-gate.ps1 -Action open` at `12:55:03`–`12:55:07`:
  device verified `CPH1938` / `QCAENF75C65P8SPB` / Android 11; PhoneBox `8765`
  and Iriun already running; scrcpy PID `4748`; ADB child `18048` with PPID
  `4748`; `scid=755dcba5`; hidden display `11`.
- Dynamically discovered positive virtual display:
  `DisplayDeviceInfo{"scrcpy", displayId 11, type VIRTUAL, state ON,
  uniqueId "virtual:com.android.shell,2000,scrcpy,0", 1080x2340}`. No display
  `0` fallback and no manufactured ID.
- Shared ADB server PID `15204` was preserved throughout.
- Benign clock launched on display `11`; a real window with `mDisplayId=11` was
  observed. `uiautomator dump --display 11` was used only for metadata
  diagnostics and never promoted to `VERIFIED`.
- `scripts\phone-gate.ps1 -Action close` at `13:17:02`–`13:17:05`: graceful
  `CloseMainWindow` returned `True`; script refused to stop changed host/child
  PIDs, then reported `GATE CLOSED state-removed=True`, `close_exit=0`.
- Post-close state at `13:17:13`–`13:17:14`: no hidden display, no scrcpy hosts,
  no owned ADB children, no state file, PIDs `4748`/`18048` absent, shared ADB
  server `15204`, PhoneBox `8765` and Iriun true, display `0` untouched.

## C. Collector bridge and physical evidence

- Established that raw app stdout/FD output is not the ADB instrumentation status
  channel (`stdout_bytes=99`, no JSON sentinel).
- Fixed the existing collector path to create a flagged `UiAutomation`; the
  existing instrumentation test now emits one bounded payload via
  `Instrumentation.sendStatus(42, status)` with key `alan_collector_payload`.
  Speculative hidden-API reflection was removed.
- Status-channel probe succeeded (`stdout_bytes=535`, JSON start/end present).
- Rebuilt with `.\gradlew.bat --offline assembleDebug assembleDebugAndroidTest
  --no-daemon`; `BUILD SUCCESSFUL`.
- Final APKs installed with `adb -s QCAENF75C65P8SPB install -r`, both `Success`,
  exit `0`:
  - app `545866C34AFD69B2E7798E63089C7D71C38B2A4C71431677E7FB05FEA678E541`
  - androidTest `E75DAE45EF66F06E34661AFD4364892BA1CE08866EE389A61A67FBE44591BBAB`
- Unmodified `PhoneTransport.capture_collector_snapshot()` received correlated
  physical payload `obs_b50b5f17564b`: `ok=true`, `transport_closed=true`,
  `display_id=11`, `1080x2340`, `association_status=UNAVAILABLE`,
  `collector_status=NO_TARGET_WINDOWS`, zero observations/elements/target
  windows, `dropped_collector_payloads=0`.
- Hidden `Instrumentation.createUiAutomation(...)` factory absent on this ROM.
  Shell-privileged `UiAutomationConnection` rejected as a permission-boundary
  violation. No display `0` fallback was used.
- Classification: Phase 3D-E `BLOCKED` / `COLLECTOR_FAILURE`; Phase 3D-F
  `BLOCKED`; no allowlisted action executed.

## D. Source and regression work

- `src/alan/core/model_intent_resolver.py` was present and imported by
  `src/alan/runtime.py`; the earlier `NameError: ModelIntentResolver` regression
  was revalidated as resolved, including
  `ReloadRouterVisionTest.test_reload_router_rebinds_ami_and_vision_state`.
- Added four offline reliability tests in `tests/test_phase_6_reliability.py`:
  queue-drop counting, closed-transport intake rejection, supervisor restart
  flapping, and hung-but-alive scheduler worker snapshot.
- Added a small fail-open guard to the existing `PhoneTransport` collector
  intake: closed transports now raise `PhoneDisconnected` instead of accepting
  a payload.
- Focused reliability/bridge/collector result: `71 passed, 24 subtests passed`,
  exit `0`.
- `python -m compileall -q src/alan tests`: exit `0`.
- Pester 3.4.0 gate suite command:
  `powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-Pester -Script 'C:\work\Alan\tests\phone-gate.tests.ps1' -PassThru -Quiet -EnableExit"`.
  Result: `36 total, 36 passed, 0 failed, 0 skipped, process exit 0, wall
  duration 2.52s`.
- Final combined regression command (exact suite recorded in the final report):
  `503 passed, 130 subtests passed`, pytest `12.36s`, wall `13.14s`, exit `0`.
  No test was weakened to obtain the green result.

## E. Safety and configuration

Final loaded values:

```text
autonomy_enabled=False
collector_bridge_enabled=False
allowlist=phone.back,phone.key,phone.open_app,phone.swipe,phone.tap
phone_text_present=False
phone.locate_present=False
phone.key restricted to BACK
vision_enabled=True
camera_enabled=True
config/settings.toml: no [phone], autonomy, or collector-bridge override
```

No messaging/social posting, payments, account changes, credential entry,
permission elevation, arbitrary shell execution, unrestricted settings changes,
unapproved installs, or unverified UI interactions occurred. No raw payload,
hierarchy, or accessibility text was logged.

## F. Documentation

Updated without deleting historical evidence:

- `docs/ALAN_DEVICE_INTEGRATION_FINAL_REPORT.md` — final A–J addendum and
  authoritative current statuses.
- `docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md` — current phase ledger and
  3D-E blocker update.
- `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md` — full final physical evidence
  addendum.
- `docs/PHASE_3D_F_END_TO_END_PHONE_VALIDATION_REPORT.md` — current blocked
  status and physical evidence summary.
- `docs/PHASE_4_IRIUN_INTEGRATION_REPORT.md` — final PARTIAL status evidence.
- `docs/PHASE_5_PHONEBOX_INTEGRATION_REPORT.md` — final BLOCKED status evidence.
- `docs/PHASE_6_RELIABILITY_REPORT.md` — added tests and no-soak evidence.
- `docs/ALAN_AUTONOMOUS_EXECUTION_LOG.md` — this log.

## G. Final status

`3D-E BLOCKED (COLLECTOR_FAILURE)`, `3D-F BLOCKED`, `Phase 4 PARTIAL`,
`Phase 5 BLOCKED`, `Phase 6 BLOCKED`. No physical integration phase is
`COMPLETE`. The repository remains uncommitted to preserve concurrent work.

## H. 2026-11-23 root-cause investigation addendum

Chronology (local time, serial pinned throughout):

- 13:38 — baseline re-read: branch/HEAD, dirty state, gate and gate-test hashes,
  final report, 3D-E report, roadmap, execution log, APK hashes, and authoritative
  collector/transport source. Gate status confirmed closed.
- 13:40:03–13:40:06 — authorized `phone-gate.ps1 -Action open`; identity
  `QCAENF75C65P8SPB`/`CPH1938`/Android 11; hidden display dynamically assigned
  `12`; `scid=32e58b65`.
- 13:41–13:55 — 13 bounded, non-interactive collector instrumentations with
  distinct `obs_diag_...` correlations. All returned `NO_TARGET_WINDOWS` /
  `UNAVAILABLE`; `windows_seen` was empty or display-`0` only; no display-`12`
  window, observation, or actionable geometry. One run exposed a negative
  display-`0` `window_type=-1` that Python rejected as malformed (secondary
  defect, recorded not fixed).
- 13:43 — Android API/ AOSP research returned: documented cross-app
  `UiAutomation`, API 30 all-display enumeration, empty non-null result allowed,
  interactive-window restriction, and Android 11 valid-display exclusions.
- 13:43:57–13:44:00 — authorized gate `close`; `state-removed=True`.
- 13:44:08 — cleanup verified: hidden display empty, no scrcpy/owned ADB child
  processes, only display `0`, PhoneBox `8765`/Iriun/shared ADB `15204`
  preserved; Git state still `259` dirty paths and `staged=0`.
- Post-cleanup — gate Pester `36/36`; focused collector/transport pytest
  `76 passed, 24 subtests passed`.

Outcome: the first failing layer is Android accessibility/window exposure for the
hidden virtual display, not Python transport or validation. The display had
`mHasContent=false` and no WindowManager/activity windows. Because creating a
target window would require a prohibited app launch/phone action, Phase 3D-E is
now classified `BLOCKED (NO_TARGET_CONTENT / AUTHORIZATION_BLOCKED)`; Phase 3D-F,
Phase 5, and Phase 6 remain blocked, Phase 4 remains partial. No source, config,
gate, or runtime behavior was changed; only labeled documentation addenda were
appended. The 1h/4h/8h soak ladder was not started.
