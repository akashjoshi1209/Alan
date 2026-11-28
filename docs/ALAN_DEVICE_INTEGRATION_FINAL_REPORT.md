# Alan Device Integration Final Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Baseline HEAD: `4d9732598e4bcbe264067a0dd5a0d4321752c562` (`4d97325`)  
Pinned device: OPPO A9 2020 / `CPH1938` / Android 11 / ADB serial `QCAENF75C65P8SPB`

## Overall status

**BLOCKED**

The device-integration critical path remains **BLOCKED**. In the later
authorized execution, the protected gate was opened, positive virtual display
`11` was dynamically discovered, both rebuilt collector APKs were installed,
and the unmodified Python transport received a correlated physical collector
payload. The payload was non-actionable (`UNAVAILABLE` / `NO_TARGET_WINDOWS`,
zero target windows), so Phase 3D-E has no `VERIFIED` geometry and Phase 3D-F
could not be started. Gate cleanup was verified. The previously reported
`ModelIntentResolver` regression was resolved by concurrent source work and the
final combined suite is green. Source and mocked results are still not physical
validation.

The earlier baseline text is preserved in the "Historical earlier-run evidence"
subsection of the final addendum.

No physical phase is marked `COMPLETE`.

## Final phase ledger

| Stage | Status | Notes |
| --- | --- | --- |
| Earlier device phases | SOURCE_COMPLETE | Existing phone tool/transport suites; not 3D-E evidence |
| Phase 3C.1 | SOURCE_COMPLETE | Physical display association remains unverified |
| Phase 3D-A | SOURCE_COMPLETE | Mocked verification only |
| Phase 3D-B | SOURCE_COMPLETE | Source contract; final APKs rebuilt offline and installed on the pinned device |
| Phase 3D-C | SOURCE_COMPLETE | Mocked verification only |
| Phase 3D-D | SOURCE_COMPLETE | Mocked verification plus one physical transport bridge correlation; no actionable geometry |
| Phase 3D-E | BLOCKED | `COLLECTOR_FAILURE`: correlated physical payload but `NO_TARGET_WINDOWS`; no `VERIFIED` geometry |
| Phase 3D-F | BLOCKED | Depends on 3D-E; no physical allowlisted phone action performed |
| Phase 4 | PARTIAL | Source gaps closed; one bounded physical frame captured; stable Iriun identity and VISION delivery unverified |
| Phase 5 | BLOCKED | No authoritative PhoneBox protocol or adapter exists |
| Phase 6 | BLOCKED | Additional reliability tests and closed-transport guard added; physical soak ladder not started |

Allowed status tokens used here: `COMPLETE`, `SOURCE_COMPLETE`, `PARTIAL`,
`BLOCKED`, `NOT_STARTED`.

## Work completed in this execution

### Phase 3D-E evidence cleanup

- Corrected `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md` so it no longer
  describes the work as unapproved or not authorized.
- Recorded that pinned read-only ADB queries, gate `-Action status`, and the
  official Gradle wrapper build were authorized and executed.
- Preserved the display blocker, and reconciled the earlier wrapper-distribution
  timeout as `ENVIRONMENT_FAILURE` after the official retry succeeded locally.
- Normalized the report evidence table to the allowed final status tokens.

### Phase B collector build

- Initial pinned-wrapper download timeout was classified as
  `ENVIRONMENT_FAILURE`; no wrapper URL, Gradle version, SDK path, or dependency
  was substituted.
- A HEAD check returned `status=200 length=134184980`, and a retry fetched the
  declared `gradle-8.7-bin.zip`.
- Compile defects were fixed with documented public Android APIs only:
  instrumentation manifest placement, `AccessibilityServiceInfo.flags` /
  `setServiceInfo(...)`, `getBoundsInScreen(Rect)`, window enumeration shape,
  removal of hidden `isRecycled()` checks, and defensive JSON `put(...)`.
- Final command
  `.\gradlew.bat --no-daemon :app:assembleDebug :app:assembleDebugAndroidTest`
  ended with `BUILD SUCCESSFUL in 8s`.
- Debug and androidTest APK SHA-256 values were recorded in
  `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`; neither APK was installed.
- Targeted host-side collector tests: `76 passed, 24 subtests passed in 1.22s`.

### Phase G supervisor stability semantics

- `src/alan/supervisor.py` now records `healthy_since` in persisted
  `SupervisorState` and `status()`.
- `restart_streak` is no longer cleared by a single live health poll. It clears
  only after `STABLE_HEALTH_SECONDS = 60.0` of continuous healthy polls or on an
  explicit operator start. Runtime exit and automatic restart clear the
  stability window; automatic restarts still increment the streak.
- Legacy persisted state without `healthy_since` loads with the default and
  preserves all existing `SupervisorState` fields.
- New offline mocked tests cover momentary health, threshold clearing, exit
  window reset, legacy persistence, and explicit start reset.

### Phase 4 source and bounded physical evidence

- `src/alan/tools/vision.py`
  - `VisionTools` accepts and forwards `min_sample_gap_seconds`.
  - `close()` releases the camera in a `finally` block.
  - `health_snapshot()` was added later for Phase 6 and never captures a frame
    or calls a model.
- `src/alan/runtime.py`
  - Passes `settings.vision.min_sample_gap_seconds`.
  - Gates vision on `settings.vision.enabled and settings.camera.enabled`.
  - Appends `vision_tools` to runtime closeables.
- Bounded physical camera probe through the existing `CameraManager`:
  `camera_opened=True`, `camera_index=2`, `camera_name=DSHOW`,
  `camera_size=640x480`, `frame_jpeg_magic=ffd8ff`, `frame_bytes=34630`,
  `camera_released=True`, `camera_probe_exit=0`.
- Stable Iriun identity and end-to-end vision-model delivery remain unverified;
  Phase 4 is therefore `PARTIAL`.

### Phase 5 audit

- Audited the repository for a PhoneBox protocol, command schema, API client,
  adapter, authentication contract, or configuration.
- None exists in-repo. Port `8765` is only a liveness hint from gate status.
- No adapter was added because inventing one could bypass the existing phone
  safety pipeline.

### Phase 6 source hardening

- `src/alan/runtime.py`
  - Retains bus unsubscribe callables from `JsonlTrace.attach()` and
    `MemoryObserver.attach()`.
  - `close()` is idempotent and detaches runtime-owned listeners before tearing
    down their owners.
  - `status()` includes a read-only `reliability` snapshot built only from state
    already owned by the runtime. No probe, process, or thread is started.
- `src/alan/core/scheduler.py`
  - `health_snapshot()` reports tracked, live, and stale worker records without
    joining or cancelling workers.
- `src/alan/tools/phone_transport.py`
  - `health_snapshot()` reports pinned serial, closed state, active ADB
    processes, queued payloads, queue capacity, and dropped payloads.
  - Queue-full intake increments a dropped-payload counter.
- `src/alan/tools/vision.py`
  - `health_snapshot()` reports camera/vision/preview state and camera identity
    metadata without capture or model calls.
- `src/alan/supervisor.py`
  - Added `MAX_RESTART_ATTEMPTS = 3`, a persisted `restart_streak`, and circuit
    state in `status()`.
  - Automatic monitor restarts are capped; a healthy check clears the streak;
    an explicit operator start clears the streak, stale reason, and circuit.
- `tests/test_phase_6_reliability.py`
  - Added offline mocked tests for listener cleanup, repeated close,
    reliability snapshot contents, scheduler worker counts, transport counters,
    read-only vision health, supervisor cap behavior, and explicit restart
    reset.

No new background loop, probe, transport, permission, gate operation,
PhoneBox/Iriun change, or recovery action was introduced.

## Verification evidence

### Compile and mocked tests

```text
python -m compileall -q src/alan tests
exit 0
```

```text
python -m pytest -q --tb=short \
  tests/test_phase_6_reliability.py \
  tests/test_phase_4_iriun_integration.py \
  tests/test_phase_3d_a_vision.py \
  tests/test_core.py \
  tests/test_daemon.py \
  tests/test_scheduler.py \
  tests/tools/test_phone_transport.py \
  tests/tools/test_phone_grounding.py \
  tests/tools/test_phone_autonomy.py \
  tests/test_phase_3d_c_collector_pipeline.py \
  tests/tools/test_phone_display_collector.py \
  tests/test_phase_3d_d_transport_bridge.py
499 passed, 130 subtests passed in 13.16s
```

Fresh verification at 2026-11-23 09:52 superseded that historical green result.
That 09:52 failure was later superseded again by the green final verification
recorded in the final addendum below.
`src/alan/runtime.py` was modified externally at 09:52:43 while verification was
running, introducing `NameError: ModelIntentResolver` in
`_build_ami_components()`. The fresh targeted result was:

```text
10 failed, 489 passed, 130 subtests passed in 12.88s
```

Nine failures were the missing `ModelIntentResolver` import; the tenth was
`ReloadRouterVisionTest.test_reload_router_rebinds_ami_and_vision_state`
(`'' != 'openai:vision-model'`). Classification: `NEW_REGRESSION`, introduced
outside this execution's Phase B/G edits. No fix was applied because concurrent
work in `runtime.py` is active and outside this execution's scope.

Earlier combined reliability run: `419 passed, 106 subtests passed in 12.35s`.

Earlier Phase 4 targeted run:

```text
67 passed, 3 subtests passed in 0.72s
```

These results are source/mocked evidence. They do not validate a physical
collector, hidden-display association, PhoneBox integration, or soak behavior.

Full local suite was also attempted. Unfiltered collection stopped on three
GUI test modules that import PySide6; the active interpreter does not have the
declared `PySide6-Essentials==6.8.3` dependency from `requirements.txt`. With
those three collection-only modules excluded, the suite result was:

```text
2 failed, 2092 passed, 287 subtests passed in 273.48s
```

The two runtime failures were also `ModuleNotFoundError: No module named
'PySide6'` from `tests/test_neon_mic_flow.py` sidecar-log tests that import
`alan.desktop.window_neon` lazily. Classification: `ENVIRONMENT_FAILURE`, not
`NEW_REGRESSION`. No dependency was installed or changed to mask the result.
This full-suite result predates the concurrent `runtime.py` change above and is
not a current green baseline.

Logs:

- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_final_full_tests.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_final_full_tests_no_pyside.log`

### Device and display preflight

Pinned read-only ADB preflight:

```text
adb_state=device
adb_serial=QCAENF75C65P8SPB
model=CPH1938
android_release=11
```

Display evidence:

```text
DisplayDeviceInfo_entries=1
mDisplayId_entries=1
nonzero_display_ids=<none>
all_display_device_info=Built-in Screen
virtual_or_scrcpy_markers=VirtualDisplayAdapter, OverlayDisplayAdapter (no active display)
```

Saved evidence:
`C:\Users\joshi\AppData\Local\Temp\opencode\alan_phase3de\dumpsys_display.txt`.

No physical display `0` fallback was used. No display ID was hardcoded, cached,
or manufactured. Ambiguous association was not continued.

### Gradle build attempt

Authorized command:

```text
.gradlew.bat --no-daemon :app:assembleDebug :app:assembleDebugAndroidTest
```

Initial result:

```text
Downloading https://services.gradle.org/distributions/gradle-8.7-bin.zip failed: timeout
java.net.SocketTimeoutException: Connect timed out
gradle_exit=1
```

That initial timeout was an `ENVIRONMENT_FAILURE`. No alternate Gradle version
or wrapper URL substitution was attempted. The pinned wrapper later fetched the
declared distribution and the final build succeeded:

```text
BUILD SUCCESSFUL in 8s
57 actionable tasks: 2 executed, 55 up-to-date
```

Artifact hashes, AAPT checks, and the targeted test log are in
`docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`. No APK was installed and no
instrumentation was run.

### Final gate status (historical baseline)

Authorized read-only command:

```text
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status
```

Final output:

```text
2026-11-23 00:23:23 [STATUS] device=device model=CPH1938 serial=QCAENF75C65P8SPB
2026-11-23 00:23:23 [STATUS] hidden-display= scrcpy-process=False
2026-11-23 00:23:23 [STATUS] phonebox-agent(8765)=True iriun=True
2026-11-23 00:23:23 [STATUS] stay-on-while-charging=7 (7 = AC+USB+wireless)
```

Gate open/close were never run. The gate script was not modified.
Current SHA-256:
`17E741C58EB6333EC2F0D18C2363C8531C9A742D6DE90D4830DE03B5DFADE7CA`.

## Final execution addendum (2026-11-23, authoritative)

This addendum records the later authorized execution. Earlier sections remain
in the file as historical evidence; where they conflict with this addendum,
this addendum is authoritative.

### A. Scope and repository integrity

```text
branch=python-core
HEAD=4d9732598e4bcbe264067a0dd5a0d4321752c562
status_lines=259 modified=48 deleted=28 untracked=183 staged=0
git diff --cached --quiet exit=0
```

No reset, clean, revert, stage, unstage, commit, push, merge, branch switch,
history rewrite, or worktree creation was performed. Pre-existing dirty and
untracked work was preserved.

### B. Device identity and protected gate lifecycle

Authoritative gate SHA-256:
`F8EB6363DE56373EE346FE093230D9B6D990D5244578C2AA447F39AD50612E0A`.

Gate was opened and closed only through `scripts\phone-gate.ps1`:

```text
OPEN  12:55:03-12:55:07 device=CPH1938 serial=QCAENF75C65P8SPB android=11
      display=11 scrcpy_pid=4748 adb_child_pid=18048 PPID=4748 scid=755dcba5
CLOSE 13:17:02-13:17:05 graceful CloseMainWindow result=True
      GATE CLOSED state-removed=True close_exit=0
```

Positive hidden display discovery used no display `0` fallback:

```text
DisplayDeviceInfo{"scrcpy", displayId 11, type VIRTUAL, state ON,
uniqueId "virtual:com.android.shell,2000,scrcpy,0", 1080x2340}
```

Post-close verification:

```text
hidden-display= scrcpy-hosts=0 scrcpy-adb-children=0 scid= state=(none)
state_file_exists=False; owned PIDs 4748/18048 absent
shared-adb-server-pid=15204
phonebox-agent(8765)=True iriun=True
DisplayDeviceInfo entries: only Built-in Screen (display 0); display 11 absent
```

The gate emitted two termination warnings about the host/ADB child changing
before termination; the script refused to stop changed PIDs, then confirmed the
gate closed. No shared service was stopped or reconfigured.

### C. Collector bridge and physical evidence

The raw FD/stdout path was not the instrumentation bridge. The collector now
uses a flagged `UiAutomation`; the instrumentation test emits one bounded payload
via `Instrumentation.sendStatus(42, status)` with key
`alan_collector_payload`. Speculative hidden-API reflection was removed.

```text
build: .\gradlew.bat --offline assembleDebug assembleDebugAndroidTest --no-daemon
result: BUILD SUCCESSFUL
app:        size=23665   sha256=545866C34AFD69B2E7798E63089C7D71C38B2A4C71431677E7FB05FEA678E541
androidTest size=3012793 sha256=E75DAE45EF66F06E34661AFD4364892BA1CE08866EE389A61A67FBE44591BBAB
install -s QCAENF75C65P8SPB -r: both Success, exit 0
```

Unmodified Python bridge probe:

```text
correlation_id=obs_b50b5f17564b
ok=true transport_closed=true display_id=11 1080x2340
association_status=UNAVAILABLE collector_status=NO_TARGET_WINDOWS
diagnostic_window_count=0 element_count=0 observation_count=0
dropped_collector_payloads=0
```

No raw payload or accessibility text was logged. The hidden
`createUiAutomation(...)` factory is absent on this ROM; a shell-privileged
`UiAutomationConnection` was rejected as a permission-boundary violation and
was not pursued. No display `0` fallback was used. Phase 3D-E remains
**BLOCKED** / `COLLECTOR_FAILURE`, and Phase 3D-F remains **BLOCKED**.

### D. Vision and PhoneBox boundaries

Phase 4 remains **PARTIAL**: runtime/gap/release wiring is source-complete and
one bounded camera frame was captured earlier, but stable Iriun identity and an
active `VISION` provider/model delivery were not verified. Phase 5 remains
**BLOCKED**: no authoritative PhoneBox protocol, schema, adapter, or auth
contract exists; port `8765` is only a liveness hint.

### E. Verification and regression

New offline reliability coverage was added for the four previously uncovered
gaps: collector queue-drop counting, closed-transport intake rejection,
supervisor restart flapping, and a live-but-hung scheduler worker. The closed
transport guard was added to the existing `PhoneTransport` intake path; no new
transport or background loop was introduced.

```text
focused reliability/bridge/collector result: 71 passed, 24 subtests passed
python -m compileall -q src/alan tests: exit 0
Pester gate suite command:
`powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-Pester -Script 'C:\work\Alan\tests\phone-gate.tests.ps1' -PassThru -Quiet -EnableExit"`
Pester 3.4.0: total 36, passed 36, failed 0, skipped 0, process exit 0,
wall duration 2.52s
combined pytest command: python -m pytest -q --tb=short
  tests/test_phase_6_reliability.py tests/test_phase_4_iriun_integration.py
  tests/test_phase_3d_a_vision.py tests/test_core.py tests/test_daemon.py
  tests/test_scheduler.py tests/tools/test_phone_transport.py
  tests/tools/test_phone_grounding.py tests/tools/test_phone_autonomy.py
  tests/test_phase_3d_c_collector_pipeline.py
  tests/tools/test_phone_display_collector.py
  tests/test_phase_3d_d_transport_bridge.py
combined pytest: 503 passed, 130 subtests passed, exit 0
pytest duration 12.36s; wall duration 13.14s
```

The earlier `NameError: ModelIntentResolver` regression was revalidated after
concurrent source work: the source is present and imported by `runtime.py`, and
all previously failing tests, including
`ReloadRouterVisionTest.test_reload_router_rebinds_ami_and_vision_state`, now
pass. No test was weakened to obtain the green result.

### F. Safety and configuration

Final loaded settings and allowlist:

```text
autonomy_enabled=False
collector_bridge_enabled=False
allowlist=phone.back,phone.key,phone.open_app,phone.swipe,phone.tap
phone_text_present=False
phone.locate_present=False
phone.key restricted to BACK
vision_enabled=True camera_enabled=True
config/settings.toml: no [phone], autonomy, or collector-bridge override
```

No messaging/social posting, payment, account change, credential entry,
permission elevation, arbitrary shell execution, unrestricted settings change,
unapproved install, or unverified UI interaction was performed. No shell
hierarchy or `uiautomator dump` result was promoted to `VERIFIED`.

### G. Cleanup

Gate cleanup, owned process termination, state-file removal, shared-service
preservation, and display `0` preservation are recorded in section B above. The
bounded camera probe from the earlier execution released the camera. No
temporary configuration change was made, so none required restoration.

### H. Reliability soak

The sequential `1h → review → 4h → review → 8h → final review` ladder was not
started. Prerequisites remain blocked/partial (3D-E/3D-F `BLOCKED`, Phase 4
`PARTIAL`, Phase 5 `BLOCKED`). No uninterrupted duration is claimed. Phase 6
remains **BLOCKED**.

### I. Final phase status

`3D-E BLOCKED (COLLECTOR_FAILURE)`, `3D-F BLOCKED`, `Phase 4 PARTIAL`,
`Phase 5 BLOCKED`, `Phase 6 BLOCKED`. Source/mocked phases remain
`SOURCE_COMPLETE`. No physical integration phase is `COMPLETE`.

### J. Conclusion and next safe work

The highest-value remaining work is diagnostic, not generative: determine why
the collector sees `NO_TARGET_WINDOWS` on the positively discovered virtual
display, without using display `0`, shell hierarchy, privileged UI automation,
or a second transport. Do not perform any allowlisted phone action until a real
`VERIFIED` payload supplies safe geometry. Do not add a PhoneBox adapter without
an authoritative protocol. Do not start the soak ladder until the blocked
prerequisites are resolved. Keep the repository uncommitted until the user
decides how to integrate concurrent work.

### Historical earlier-run evidence (superseded)

The pre-addendum status text is retained verbatim here:

> The device-integration critical path remains blocked because Phase 3D-E cannot
> establish a positive hidden virtual display. The initial Gradle wrapper download
> timeout was resolved with the pinned official Gradle 8.7 distribution, and both
> collector APKs were built locally; no APK was installed or instrumented. No
> later physical phase was started on top of the display blocker. Source hardening
> and mocked verification were completed honestly and are reported as source/mocked
> evidence, not as physical validation. A fresh final verification also found an
> unrelated `NEW_REGRESSION` in `src/alan/runtime.py`; it is outside this
> execution's Phase B/G edits and remains unresolved.

Earlier sections also record the historical gate SHA
`17E741C58EB6333EC2F0D18C2363C8531C9A742D6DE90D4830DE03B5DFADE7CA` and no
gate-open/close state. The authoritative SHA and lifecycle are in sections B
and C above.

## Safety and boundary compliance

> Historical baseline section. The authoritative safety/config evidence is in
> sections F–G of the final addendum above.


- Repository branch remained `python-core`; HEAD remained `4d97325`.
- Nothing was staged: `staged=clean`.
- No reset, clean, revert, stage, unstage, commit, push, merge, branch switch,
  history rewrite, or worktree creation was performed.
- Pre-existing dirty and untracked work was preserved. Final working-tree
  counters: `status_lines=247 modified=48 deleted=28 untracked=171`. The working
  tree was already heavily dirty at baseline. The increase from the earlier
  `status_lines=241 modified=48 deleted=28 untracked=165` is explained by the new
  untracked report plus generated local caches; nothing was staged or committed.
- Only the pinned ADB serial `QCAENF75C65P8SPB` was used, and only for bounded
  reads. Every ADB invocation included the serial.
- No arbitrary Android shell command, rooting, flashing, factory reset,
  permission change, accessibility change, display change, text entry,
  credential entry, account, messaging, social, payment, or purchase operation
  was performed.
- `autonomy_enabled=false` and
  `PhoneSettings.collector_bridge_enabled=false` were preserved. No `[phone]`
  override, autonomy override, or collector-bridge override exists in
  `config/settings.toml`.
- Exact action allowlist remains `phone.tap`, `phone.swipe`, `phone.open_app`,
  `phone.back`, `phone.key`, with BACK only.
- Pipeline `PhoneTransport → DisplayCollector → PhoneGrounding /
  GroundingResolver → PhoneTaskExecutor → ScopedTools → ToolRegistry →
  PermissionGate` was preserved. No bypass or second transport was added.
- `scripts/phone-gate.ps1` was preserved and only `-Action status` was executed.
- PhoneBox and Iriun were not started, stopped, scanned, connected to, or
  reconfigured. No Iriun or PhoneBox configuration was changed.
- No screenshot was captured from the phone, no collector payload was obtained,
  no instrumentation was run, and no APK was installed.
- No stale shell observation was promoted to `VERIFIED`.

## Final cleanup verification

> Historical baseline section. Authoritative cleanup evidence is in addendum
> sections B and G above.


- All execution-started foreground commands completed. Fresh final checks:
  `compileall_exit=0`; the Phase 6 file returned `2 failed, 9 passed`; the full
  targeted combined suite returned `10 failed, 489 passed, 130 subtests passed`.
  These `NEW_REGRESSION` failures came from the externally modified
  `src/alan/runtime.py` and were not fixed here.
- Precise process filter for execution-owned Python, Java, Gradle, ADB-with-pinned-
  serial, and scrcpy processes returned `execution_owned_processes=none`.
- The previously recorded pre-existing ADB server (`PID 15204`) was not started
  or stopped by this execution.
- The bounded camera probe released the camera (`camera_released=True`); no
  camera resource remains held by the execution.
- No temporary configuration change was made, so none needed restoration.
- Gate state was not changed. Final authorized `-Action status` at
  `2026-11-23 09:52:49` reported `device=device model=CPH1938
  serial=QCAENF75C65P8SPB`, `hidden-display=`, `scrcpy-process=False`,
  `phonebox-agent(8765)=True`, `iriun=True`, and
  `stay-on-while-charging=7 (7 = AC+USB+wireless)`.
- PhoneBox and Iriun remain operational according to the authorized gate status.

## Blockers

> Historical baseline blockers. Current blockers are in addendum section I/J.


1. **Phase 3D-E:** no positive hidden virtual display exists. The gate reports
   `hidden-display=` and `scrcpy-process=False`, and `dumpsys display` shows only
   display `0`.
2. **Build:** resolved; the official Gradle 8.7 wrapper built both collector
   APKs locally. Installation and instrumentation remain blocked by the missing
   hidden display and approval scope.
3. **Phase 3D-F:** blocked because 3D-E did not pass.
4. **Phase 5:** no authoritative PhoneBox protocol or adapter exists. Adding one
   would risk a safety-pipeline bypass.
5. **Phase 4:** stable Iriun identity and end-to-end model delivery are not
   physically proven.
6. **Phase 6:** prerequisites are blocked or partial, so the `1h → review → 4h →
   review → 8h → review` soak ladder was not started. No thresholds were
   declared for a run that never began, and no soak was continued after failure.

## Unverified items

- Hidden-display association and collector correlation on the pinned device.
- Display-scoped screenshot capture from the collector path.
- Fixed instrumentation payload validation with a Python-minted `obs_` ID.
- Physical allowlisted phone action from verified collector evidence.
- Stable Iriun device identity and end-to-end vision-model delivery.
- PhoneBox integration.
- Daemon/supervisor integrated restart and long-running soak behavior.
- Unified daemon/supervisor operator health view.
- Scheduler hung-worker cancellation; the new snapshot only makes abandoned
  workers visible.

## Reports and artifacts

- `docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md`
- `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`
- `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md`
- `docs/PHASE_3D_F_END_TO_END_PHONE_VALIDATION_REPORT.md`
- `docs/PHASE_4_IRIUN_INTEGRATION_REPORT.md`
- `docs/PHASE_5_PHONEBOX_INTEGRATION_REPORT.md`
- `docs/PHASE_6_RELIABILITY_REPORT.md`
- `docs/ALAN_DEVICE_INTEGRATION_FINAL_REPORT.md`
- `docs/ALAN_AUTONOMOUS_EXECUTION_LOG.md`
- `tests/test_phase_4_iriun_integration.py`
- `tests/test_phase_6_reliability.py`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_gradle_final.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_targeted_tests.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseG_combined_tests.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_final_full_tests.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_final_full_tests_no_pyside.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phase3de\dumpsys_display.txt`

## Next safe work

Do not start another physical phone phase until a positive hidden virtual
display is available and an explicit approval scope covers installation and
instrumentation. The local official-wrapper build artifacts are ready; do not
substitute artifacts. Do not add a PhoneBox adapter without an authoritative
protocol contract. Once 3D-E/3D-F, stable Iriun identity, and Phase 5 have a
safe physical chain, define written thresholds before each soak step and run the
1h/4h/8h ladder sequentially, stopping at the first failure.

## Addendum K — Phase 3D-E root-cause investigation (2026-11-23)

This addendum supersedes the earlier generic `COLLECTOR_FAILURE` classification
with an evidence-backed root cause. It does not change any historical evidence
above. Authorized physical work was limited to `phone-gate.ps1` open/status/close,
collector instrumentation, and non-interactive validation. No tap, swipe, key
event, app launch, permission change, settings change, or PhoneBox/Iriun change
was performed.

### Baseline and artifact integrity

- Branch `python-core`, HEAD `4d9732598e4bcbe264067a0dd5a0d4321752c562`.
- Working tree before and after: `status_lines=259`, `modified=48`, `deleted=28`,
  `untracked=183`, `staged=0`; `git diff --cached --quiet` exit `0`.
- `scripts/phone-gate.ps1` SHA-256
  `F8EB6363DE56373EE346FE093230D9B6D990D5244578C2AA447F39AD50612E0A`;
  `tests/phone-gate.tests.ps1` SHA-256
  `D7139A571DA4392092DA56CF8E9814C02639557427C59517E7B00D6DB5C7213F`.
- Installed packages already present: `com.alan.phone.displaycollector`
  versionCode 1/versionName 1.0 and `com.alan.phone.displaycollector.test`.
  Local APK hashes still matched the recorded artifacts: app
  `545866C34AFD69B2E7798E63089C7D71C38B2A4C71431677E7FB05FEA678E541`,
  androidTest `E75DAE45EF66F06E34661AFD4364892BA1CE08866EE389A61A67FBE44591BBAB`.
  No APK was rebuilt, installed, or replaced during this investigation.

### Physical chronology and display identity

- Gate opened at 13:40:03: serial `QCAENF75C65P8SPB`, model `CPH1938`,
  Android 11 / SDK 30, hidden display assigned dynamically as `12`
  (not assumed from the earlier display `11`), `scid=32e58b65`.
- Every ADB operation was issued through `PhoneTransport`, whose argv builder at
  `src/alan/tools/phone_transport.py:546-547` always injects
  `-s QCAENF75C65P8SPB`.
- Instrumentation package/runner:
  `com.alan.phone.displaycollector.test/androidx.test.runner.AndroidJUnitRunner`;
  test class `com.alan.phone.displaycollector.DisplayCollectorInstrumentationTest#collect`.
- Thirteen bounded instrumented invocations were run between 13:41 and 13:55,
  with distinct correlations including `obs_diag_20261123t1341a`,
  `obs_diag_20261123t1345b`, `obs_diag_20261123t1346c`,
  `obs_diag_20261123t1350_0..2`, and `obs_diag_20261123t1355_0..6`.
  ADB exit code was `0` for every invocation; no collector crash occurred.

### Collector, display, and window evidence

Across all runs:

- `collector_status=NO_TARGET_WINDOWS`, `association_status=UNAVAILABLE`,
  `observation_count=0`, and no actionable geometry.
- `UiAutomation` initialization succeeded: the `UI_AUTOMATION_UNAVAILABLE` branch
  at `DisplayAccessibilityCollector.java:227-230` was never taken.
- `getWindowsOnAllDisplays()` returned a non-null structure: the
  `WINDOWS_UNAVAILABLE` branch at `DisplayAccessibilityCollector.java:241-246`
  was never taken.
- `windows_seen` was either empty or contained only physical display `0` windows
  (`window_type=1`, `root_available=true`, window IDs changing between runs).
  No window with `display_id == 12` was ever emitted.
- `dumpsys window windows` returned zero references to display `12`.
  `dumpsys activity displays` returned zero display-`12` headers/references.
- `dumpsys display` for the hidden display showed `mHasContent=false`,
  `state ON`, `type VIRTUAL`, `owner com.android.shell (uid 2000)`,
  `FLAG_PRESENTATION`, `FLAG_OWN_CONTENT_ONLY`, unique id
  `virtual:com.android.shell,2000,scrcpy,0`, and 1080x2340 metrics. No
  `FLAG_PRIVATE` was present. Physical display `0` remained the only other
  display.

### First failing layer and root cause

The first failing layer is the Android accessibility/window layer, before the
Python transport, validator, queue, or executor:

1. `Api30.collect()` requests the correct documented flag at
   `DisplayAccessibilityCollector.java:221-236` before enumerating at
   `:241-242`.
2. It flattens every non-null per-display list at `:257-268` and records safe
   metadata via `describeWindow()` at `:278-283` / `:369-380`.
3. `anyTarget` is set only when a window's own `getDisplayId()` equals the
   requested display ID at `:278-288`.
4. With no such window, `:334-336` correctly emits `NO_TARGET_WINDOWS`.

Authoritative Android 11/API 30 findings from the parallel research:
`UiAutomation` is cross-application; `getWindowsOnAllDisplays()` is the supported
all-display API and returns a non-null, possibly empty `SparseArray` keyed by
display ID; it reports only windows a sighted user can interact with; and AOSP
11 tracks windows only for valid displays, excluding overlay displays and
private virtual displays not owned by System UI. The collector's public-API
approach is therefore correct; the empty result here means the hidden virtual
display exposed no accessibility-interactive window in the tracked display set.
The observed `mHasContent=false` plus zero WindowManager/activity references
confirm there was no window content to report. Repeated runs over roughly
fifteen minutes rule out a simple startup race.

### Downstream layers verified

- Python validation returned `association_status=UNAVAILABLE`,
  `rejection_category=association_unavailable`, `actionable=false`, and preserved
  display `12` / 1080x2340 from `DisplayManager` metrics.
- Queue acceptance and consumption worked: one payload queued, accepted with the
  matching correlation, then taken; `queued_collector_payloads` returned to `0`.
  No credential fields were present; no raw payload, hierarchy, or accessibility
  text was logged.

### Secondary defect (not the 3D-E root cause)

One run (`obs_diag_20261123t1355_6`) exposed a display-`0` window with
`window_type=-1`. `describeWindow()` at
`DisplayAccessibilityCollector.java:369-380` does not sanitize negative
`window_id`/`window_type`, while `buildObservation()` does sanitize them at
`:415-422`. Python `_diagnostic_windows()` at
`src/alan/tools/phone_display_collector.py:398-403` then rejects the diagnostic
payload as `malformed_payload`. This is reproducible but does not affect target
association: the offending window was on display `0`, never display `12`.
A minimal evidence-backed follow-up would clamp negative diagnostic IDs/types to
`0` in `describeWindow()` and add a focused test. It was not applied here because
it cannot produce a `VERIFIED` payload and would require an APK rebuild/install
outside the authorization needed for the primary blocker.

### Repairability and blocker

No existing-architecture repair can make this run succeed: the collector cannot
report a target window that Android and WindowManager do not expose. Creating or
populating a window on the hidden display would require an app launch or other
phone interaction, which this authorization explicitly forbids. Falling back to
physical display `0`, using shell hierarchy, hidden APIs, reflection, or a
shell-privileged `UiAutomationConnection` would weaken the display-association
boundary and is rejected. This is therefore an **authorization/content blocker**,
not a Python transport defect. Phase 3D-E remains `BLOCKED`, now classified as
`NO_TARGET_CONTENT` / `AUTHORIZATION_BLOCKED`; Phase 3D-F remains `BLOCKED`.

### Cleanup and verification

- Gate closed at 13:43:57–13:44:00, `state-removed=True`, `scid=32e58b65`.
- Post-close status: `hidden-display=` empty, `scrcpy-hosts=0`,
  `scrcpy-adb-children=0`, `scid=` empty, state `(none)`; no scrcpy process and
  owned PIDs `25796`/`16024` absent; `dumpsys display` shows only `mDisplayId=0`.
  Shared ADB server `15204`, PhoneBox `8765`, Iriun, and stay-on-while-charging
  `7` were preserved.
- Focused verification: Pester gate suite `36/36`, exit `0`; focused collector
  pytest `76 passed, 24 subtests passed in 0.84s`.
- No source, config, gate, test, or documentation behavior was changed except
  the clearly labeled documentation addenda describing this investigation.
