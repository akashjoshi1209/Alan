# Phase 3D-E Physical Display Collector Validation Report

Date: 2026-11-22, updated 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
HEAD: `4d97325`  
Authorized device: OPPO A9 2020 / `CPH1938` / Android 11 / ADB serial `QCAENF75C65P8SPB`

## Status

**BLOCKED** / failure class `COLLECTOR_FAILURE`

Current outcome: the protected gate was opened, positive virtual display `11`
was dynamically discovered, both rebuilt APKs were installed, and the
unmodified Python bridge received a correlated physical collector payload. The
payload remained non-actionable (`UNAVAILABLE` / `NO_TARGET_WINDOWS`, zero target
windows), so no `VERIFIED` geometry was obtained. Gate cleanup was verified.

The table below is the earlier baseline and is preserved as historical
evidence. The authoritative current evidence is in the final addendum at the
end of this report.

| Evidence class | Status | Note |
| --- | --- | --- |
| Source audit of Android collector trust boundary | COMPLETE | Read-only source audit |
| Source audit of Python validator/transport/executor trust boundary | COMPLETE | Read-only source audit |
| Gradle/build reproducibility audit on paper | COMPLETE | Configuration inspected; superseded by local build below |
| Mocked regression baseline | COMPLETE | Source/mocked only |
| Pinned ADB/read-only preflight | COMPLETE | Identity matched |
| Gate `-Action status` | COMPLETE | Read-only; no state change |
| Gradle build | SOURCE_COMPLETE | Official 8.7 wrapper built both APKs locally |
| APK/instrumentation install | NOT_STARTED | Blocked by absent display and approval scope; artifacts exist |
| Instrumentation run | NOT_STARTED | Blocked by absent display |
| ADB/device query | COMPLETE | Pinned and identity-matched |
| Gate open/close | NOT_STARTED | Only read-only `-Action status` was authorized and run |
| Physical display association evidence | BLOCKED | No positive virtual display found |
| Physical screenshot/collection correlation evidence | NOT_STARTED | No correlated capture obtained |
| PhoneBox/Iriun interference check during physical validation | NOT_STARTED | No physical validation run occurred |

This phase performed pinned read-only ADB identity/display queries, one
gate `-Action status`, authorized Gradle wrapper builds, and source/mocked
checks. It built both APKs locally but did not install an APK, run
instrumentation, capture a screenshot, change permissions or accessibility
settings, change a display, or manipulate PhoneBox/Iriun. Gate open/close were
not run.

## Scope and preservation

The audit covered:

- `android/display-collector/**`
- `src/alan/tools/phone_display_collector.py`
- `src/alan/tools/phone_transport.py`
- `src/alan/tools/phone_autonomy.py`
- `src/alan/tools/phone.py`
- `src/alan/tools/phone_grounding.py`
- `src/alan/runtime.py`
- `src/alan/config.py`
- `tests/test_phase_3d_b_display_collector.py`
- `tests/test_phase_3d_c_collector_pipeline.py`
- `tests/test_phase_3d_d_transport_bridge.py`
- existing Phase 3D-B, 3D-C, and 3D-D reports

No new duplicate system was introduced. The existing `PhoneTransport`,
validator, queue, `GroundingResolver`, `PhoneTaskExecutor`, `PermissionGate`,
runtime wiring, and Android collector remain the authoritative components.

## Android collector trust-boundary audit

### Verified source claims

| Requirement | Evidence | Finding |
| --- | --- | --- |
| Uses `UiAutomation.getWindowsOnAllDisplays()` | `DisplayAccessibilityCollector.java:225` | Present. Interactive-window flag is set/restored at `:207-218` and `:328-335`. |
| Reads actual display ID from `AccessibilityWindowInfo.getDisplayId()` | `DisplayAccessibilityCollector.java:249` | Present, per window from `windows.valueAt(index)` at `:241`. |
| Caller ID is only a target, never proof | `DisplayAccessibilityCollector.java:93`, `:249-263`, `:433`, `:481`, `:506` | Envelope `display_id` is expected target; observed IDs are taken from each window. |
| Independently compares observed ID to target | `DisplayAccessibilityCollector.java:256-258`, `:406-413` | Non-target windows are skipped; `buildObservation()` rejects invalid and conflicting IDs. |
| Bounds bound to the observed window/display | `DisplayAccessibilityCollector.java:390-392`, `:464-486`, `:529-533` | `window.getBounds()` comes from the same window whose `getDisplayId()` supplied the display. No physical display `0` fallback exists. |
| Dimensions from actual display information | `DisplayAccessibilityCollector.java:130-146`, `:110-117`, `:485-486` | `DisplayManager.getDisplay(id).getRealMetrics()` is used; source is `DisplayManager`. |
| Missing/ambiguous/conflicting/inaccessible paths fail closed | `DisplayAccessibilityCollector.java:105-126`, `:208-229`, `:307-327`, `:393-460` | These paths downgrade to `UNAVAILABLE`, `CONFLICT`, or `UNVERIFIED`; they do not yield `VERIFIED`. |
| `VERIFIED` is narrowly gated | `DisplayAccessibilityCollector.java:310-322` | Requires at least one target window, no conflict/unavailable/unverified aggregate state, and first collector status `OK`. |
| Correlation and timestamps included | `DisplayAccessibilityCollector.java:91-92`, `:172-181`, `:462-466`, `:472-491` | `obs_` IDs are shape-checked; `Instant.now()` supplies ISO-8601 UTC timestamps; both are propagated to hierarchy and observations. |
| Output bounded and single-line sentinel JSON | `DisplayAccessibilityCollector.java:46-52`, `:148-170`, `:183-193`, `:540-548`; `DisplayCollectorInstrumentationTest.java:24-25`, `:43` | Windows, nodes, depth, text, fields, status, and output bytes are capped. Host emits one `__ALAN_COLLECTOR_JSON__<JSON>__ALAN_COLLECTOR_END__` line. |

### Source limitations and assumptions

- `SparseArray` keys are not used for identity; the collector trusts each OS
  window's own `getDisplayId()`. This is an OS API trust assumption, not a
  caller-echo path.
- Multiple valid target windows are not treated as ambiguous; each must still
  independently verify. This is a semantic assumption that must be observed on
  hardware.
- `cleanId()` permits 121–200 characters, but `validCorrelationId()` rejects
  them, so the outcome is fail-closed `INVALID_ARGUMENT`.
- A dead negative-window-ID check at `:414-417` is harmless because negative
  IDs are normalized earlier.
- The AGP default Java compatibility is relied on; no explicit `compileOptions`
  are present. `java.time.Instant` is available at `minSdk 30`.

**Trust conclusion:** The source implements the required boundary: the
caller-supplied display ID is a request only. Actual display identity, bounds,
and metrics are derived from Android-observed windows and `DisplayManager`, and
failure paths do not produce `VERIFIED`. Physical API behavior remains unproven.

## Gradle/build reproducibility audit — paper only

| Item | Observation |
| --- | --- |
| Wrapper | `gradle-8.7-bin.zip`, `validateDistributionUrl=true`, wrapper JAR and scripts present. |
| Plugin | AGP `8.5.2` declared in root `build.gradle`, applied in `app/build.gradle`; Gradle 8.7 satisfies the documented minimum. |
| Module | `namespace`/`applicationId` = `com.alan.phone.displaycollector`; `compileSdk 34`, `minSdk 30`, `targetSdk 34`. |
| Runner | `androidx.test.runner.AndroidJUnitRunner` in `app/build.gradle`; instrumentation manifest has matching `targetPackage`. |
| Source reuse | `app/build.gradle` `sourceSets` maps `../src/main/java` to the existing Phase 3D-B collector source. |
| Dependencies | Runner `1.5.2`, core `1.5.0`, ext.junit `1.1.5`, a mutually consistent published set. |
| SDK environment (read-only) | `ANDROID_HOME`/`ANDROID_SDK_ROOT` = `C:\Users\joshi\tools\android-sdk`; `JAVA_HOME` = `C:\Program Files\Microsoft\jdk-17.0.20.101-hotspot`; platforms include `android-34`; build-tools `34.0.0`, `35.0.0`, `36.0.0`; `adb.exe` exists. |
| `local.properties` | Absent and ignored by `.gitignore`; SDK discovery is via environment variables. |

Local build verification:

- The declared Gradle 8.7 distribution was fetched by the pinned official
  wrapper after the initial timeout.
- AndroidX artifact resolution, compilation, and APK packaging completed
  locally with `BUILD SUCCESSFUL in 8s`.
- AAPT checks confirmed the debug and androidTest packages and the declared
  instrumentation runner/target package.
- Compile and packaging behavior is build-validated locally. APK installation,
  instrumentation execution, and on-device runtime behavior remain unverified.
- Full evidence and APK hashes are in `docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`.

## Python trust-boundary audit

### Verified source claims

| Requirement | Evidence | Finding |
| --- | --- | --- |
| Only `VERIFIED` association is actionable | `phone_display_collector.py:667-672`, `:681-684`, `:708-709` | Actionable geometry requires observations, `combined_association == VERIFIED`, no rejection, and collector status `OK`; non-actionable elements have `bounds = None`. |
| Expected IDs cannot manufacture association | `phone_display_collector.py:481-498`, `:543`, `:649`; `phone_transport.py:253-257` | Correlation and display equality are hard gates; association is evaluated separately. Correlation shape is bounded. |
| Freshness and dimensions enforced | `phone_display_collector.py:464-468`, `:500-516`, `:565-572` | Max age clamped to 1–10 s; timestamps must be timezone-aware and non-future; dimensions positive and bounded; deltas bounded. |
| Metadata conflicts fail closed | `phone_display_collector.py:552-563`, `:590-603`, `:636-639`; `phone_transport.py:448-451` | Correlation/display/dimension/hierarchy conflicts produce `ASSOCIATION_CONFLICT` and are rejected before queueing. |
| ADB boundary is pinned and fixed-argv | `phone_transport.py:73`, `:402-410`, `:488-495`, `:526-527` | Constructor rejects any serial other than `QCAENF75C65P8SPB`; every argv is prefixed `adb -s QCAENF75C65P8SPB` and uses `shell=False`. |
| Output bounded and redacted | `phone_transport.py:84-108`, `:496-509`, `:529-549` | Collector output cap, strict JSON extraction, fixed stderr categories, and `PhoneError` redaction are present. Bridge status has only `ok`, `correlation_id`, `display_id`, `actionable`. |
| Shell hierarchy is non-authoritative | `phone_transport.py:737-819`; `phone_grounding.py:101-104`, `:457-475` | `ui_tree` is diagnostic; `ui_hierarchy` marks association `unverified_by_command`; only the exact `"verified"` token is accepted. |
| Grounding is sole authority | `phone_grounding.py:707-762`, `:234-246`, `:258-261` | `VALIDATED` needs verified association and exactly one clickable match with real bounds; unverified → `BLOCKED`; vision-only is rejected. |
| Coordinates bounded by verified geometry | `phone_autonomy.py:779-782`, `:867-881` | Every coordinate must lie within real bounds and authoritative display dimensions before dispatch. |
| Safety defaults unchanged | `config.py:449`, `:453`, `:461`, `:473`, `:482-483`; `phone_autonomy.py:39-41`, `:389-390`, `:622-625`, `:907-908`, `:915-920` | `autonomy_enabled=False`, `collector_bridge_enabled=False`, `require_action_verification=True`; exact action set remains `tap`, `swipe`, `open_app`, `back`, `key` with BACK-only key. |

### Source limitations

The Python tests use synthetic payloads and fake transports whose `_run()`
raises on any ADB call. They prove contract wiring and fail-closed behavior, not
on-device collector output, real display association, real screenshot binding,
or physical action success.

`config/settings.toml` contains no `[phone]` override and no
`autonomy_enabled`/`collector_bridge_enabled` key, so source defaults apply.

## Mocked baseline

Command executed:

```powershell
$env:PYTHONPATH='src'
python -m compileall -q src/alan
python -m pytest tests/test_phase_3d_d_transport_bridge.py tests/test_phase_3d_c_collector_pipeline.py tests/test_phase_3d_b_display_collector.py tests/tools/test_phone_display_collector.py tests/tools/test_phone_transport.py tests/tools/test_phone_grounding.py tests/tools/test_phone_autonomy.py tests/tools/test_phone.py -q --tb=short
```

Result:

```text
213 passed, 24 subtests passed in 2.40s
MOCKED_BASELINE_OK
```

`compileall` exited `0`. These results are mocked/source evidence only and must
not be described as physical validation.

## Physical preflight evidence (2026-11-23)

Read-only, pinned preflight executed successfully:

```text
adb_state=device
adb_serial=QCAENF75C65P8SPB
model=CPH1938
android_release=11
gate: device=device model=CPH1938 serial=QCAENF75C65P8SPB
gate: hidden-display= scrcpy-process=False
gate: phonebox-agent(8765)=True iriun=True
```

`adb -s QCAENF75C65P8SPB shell dumpsys display` was captured to a temporary
evidence file outside the repository. Parsing that capture found:

```text
DisplayDeviceInfo_entries=1
mDisplayId_entries=1
nonzero_display_ids=<none>
all_display_device_info=Built-in Screen
virtual_or_scrcpy_markers=VirtualDisplayAdapter, OverlayDisplayAdapter (no active display)
```

The only display is physical display `0`. There is no dynamically discoverable
positive hidden virtual display, and the gate reports `scrcpy-process=False`.
Using display `0` or manufacturing a display ID is prohibited. This is a hard
blocker for Phase 3D-E.

### Build attempt evidence

The authorized existing wrapper was run:

```text
.\gradlew.bat --no-daemon :app:assembleDebug :app:assembleDebugAndroidTest
```

The first attempt failed before project configuration while downloading the
wrapper distribution:

```text
Downloading https://services.gradle.org/distributions/gradle-8.7-bin.zip failed: timeout
Caused by: java.net.SocketTimeoutException: Connect timed out
gradle_exit=1
```

That was an `ENVIRONMENT_FAILURE`. No workaround (for example, substituting a
different Gradle version or editing the wrapper URL) was attempted. A HEAD check
returned `status=200 length=134184980`, and a retry with the same official
wrapper fetched the declared distribution.

Subsequent authorized builds exposed concrete source defects, which were fixed
with documented public Android APIs only. The final run ended with:

```text
BUILD SUCCESSFUL in 8s
57 actionable tasks: 2 executed, 55 up-to-date
```

APK hashes, AAPT output, logs, and host-side test results are in
`docs/PHASE_B_COLLECTOR_BUILD_REPORT.md`. No APK was installed, and no
instrumentation was run.

### Consequence

Both APKs were built locally, but no APK was installed. No instrumentation was
run. No screenshot was captured. No collector payload was obtained from the
device. No display association was verified. Physical Phase 3D-E acceptance
criteria remain **unevaluated** and the phase is **BLOCKED** solely because no
positive hidden virtual display and approval scope are available.

## Physical validation procedure — preauthorized, not completed

The following is the bounded procedure authorized by the current master scope.
It was stopped at the missing-display blocker; the build prerequisite is now
satisfied locally. Commands below are recorded for reproducibility; the blocked
physical steps were not executed.

### Preconditions

- Keep `autonomy_enabled=False` and `collector_bridge_enabled=False`. A temporary
  controlled bridge change, if ever required, must be restored immediately.
  None was performed.
- Preserve PhoneBox/Iriun configuration. Do not switch cameras, devices,
  displays, apps, settings, or permissions.
- Every ADB invocation must include `-s QCAENF75C65P8SPB`.

### Proposed sequence

1. **Confirm repository state.** Record branch, HEAD, staged diff, and relevant
   file states.
2. **Device identity preflight** (preauthorized bounded read; executed):

   ```text
   adb -s QCAENF75C65P8SPB get-state
   adb -s QCAENF75C65P8SPB get-serialno
   adb -s QCAENF75C65P8SPB shell getprop ro.product.model
   adb -s QCAENF75C65P8SPB shell getprop ro.build.version.release
   ```

   Stop on any mismatch with `QCAENF75C65P8SPB`, `CPH1938`, or Android 11.

3. **Dynamic display discovery** (preauthorized bounded read; executed, blocked):

   ```text
   adb -s QCAENF75C65P8SPB shell dumpsys display
   ```

   Discover a positive, non-physical scrcpy display at call time. Never use
   display `0`, never cache/assume an ID, and stop if discovery is ambiguous.

4. **Gate status only** (preauthorized read-only gate action; executed):

   ```text
   powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status
   ```

   Gate open/close remain outside the authorized master scope and were not run.

5. **Build** (preauthorized; attempted and blocked by wrapper download):

   ```text
   .\gradlew.bat --no-daemon :app:assembleDebug :app:assembleDebugAndroidTest
   ```

6. **Install** (preauthorized in principle; not reached):

   ```text
   adb -s QCAENF75C65P8SPB install -r app\build\outputs\apk\debug\app-debug.apk
   adb -s QCAENF75C65P8SPB install -r app\build\outputs\apk\androidTest\debug\app-debug-androidTest.apk
   ```

7. **Run fixed instrumentation** (preauthorized in principle; not reached), using a
   Python-minted `obs_...` ID and the dynamically discovered display ID. Do not
   substitute a hardcoded display ID:

   ```text
   adb -s QCAENF75C65P8SPB exec-out am instrument -w -e correlation_id obs_... -e display_id <dynamically-discovered-positive-id> -e class com.alan.phone.displaycollector.DisplayCollectorInstrumentationTest#collect com.alan.phone.displaycollector.test/androidx.test.runner.AndroidJUnitRunner
   ```

8. **Capture correlated evidence.** Capture a screenshot only through an
   approved mechanism that can target the discovered positive display. If no
   independent display-scoped screenshot path exists, stop and record the
   blocker rather than using physical display `0` or manufacturing metadata.
9. **Validate through existing Python pipeline.** Parse the single sentinel JSON
   line with existing extraction, run the existing validator, enqueue only a
   valid correlated payload, and verify `VERIFIED` association, dimensions,
   timestamp freshness, and `actionable=True`.
10. **Negative cases where practical.** Wrong requested display ID, missing
    window, multiple ambiguous windows, stale observation, conflicting display
    IDs, missing dimensions, and malformed collector response. All must fail
    closed and expose no actionable geometry.
11. **Preserve coexistence.** Check that PhoneBox and Iriun remain operational
    without changing their configuration. Any interference stops the test.
12. **Restore and record.** Restore any temporary setting and record raw
    evidence categories, rejection categories, and final gate state without
    exposing raw UI text, credentials, or screenshots in logs.

## Stop conditions

Stop immediately if:

- the connected serial, model, or Android version does not match;
- any ADB command would lack `-s QCAENF75C65P8SPB`;
- no positive virtual display is discovered, or discovery is ambiguous;
- physical display `0` is the only available fallback;
- the collector cannot independently report the window's actual display ID;
- the actual ID does not match the dynamically discovered target;
- association is `UNVERIFIED`, `UNAVAILABLE`, `CONFLICT`, stale, or ambiguous;
- screenshot and collector observation cannot be correlated to the same display
  and observation cycle;
- shell hierarchy is proposed as authoritative evidence;
- raw screen text, credentials, tokens, or sensitive content would be logged;
- PhoneBox or Iriun is disturbed;
- gate open/close or any permission, accessibility, display, app, or device
  setting change is proposed outside the authorized master scope.

## Acceptance criteria — not yet evaluated

- [ ] Android independently reports the actual window display ID.
- [ ] Actual ID matches the dynamically discovered positive target.
- [ ] Screenshot and collector observation belong to the same intended display
      and observation cycle.
- [ ] Python accepts the observation as `VERIFIED`.
- [ ] Invalid or ambiguous observations fail closed with no actionable geometry.
- [ ] No physical display fallback occurs.
- [ ] PhoneBox and Iriun remain operational.

None can be checked until a physical run with a positive hidden virtual display,
built artifacts, and an explicit approval scope is available.

## Blockers and unexecuted steps

The master scope preauthorized bounded physical and build operations under the
device, display, and gate constraints. Nothing further was executed because one
hard physical blocker remains: no positive hidden virtual display exists. The
initial Gradle distribution timeout was resolved locally with the pinned
official wrapper.

### Executed under the authorized scope

- Pinned ADB reads: `get-state`, `get-serialno`, `getprop ro.product.model`,
  `getprop ro.build.version.release`, and `shell dumpsys display`.
- Gate `-Action status` only; no state-changing gate command.
- Authorized `gradlew.bat --no-daemon :app:assembleDebug
  :app:assembleDebugAndroidTest` runs; the first download attempt failed, and
  later runs succeeded after public-API source corrections.
- Source audit and mocked regression baseline.

Result: identity matched `QCAENF75C65P8SPB` / `CPH1938` / Android 11; no positive
hidden virtual display was found; PhoneBox and Iriun were reported present. No
device, gate, PhoneBox, Iriun, permission, or display state was changed.

### Not reached

1. APK install to `QCAENF75C65P8SPB`.
2. Fixed collector instrumentation with a Python-minted `obs_` ID and a
   dynamically discovered positive display ID.
3. Correlated display-scoped screenshot attempt and validator intake.
4. Bounded negative cases and coexistence checks.
5. Gate open/close, which remains outside the authorized master scope.

Phase 3D-E remains **BLOCKED** until both prerequisites are satisfied. No
additional approval request is pending from this report; the stop is due to
technical blockers, not an unapproved operation.

## Final addendum — later authorized execution (2026-11-23)

This addendum supersedes the earlier "no positive display / no APK installed"
status. The earlier text and evidence above are retained deliberately as the
historical record.

### Status

**BLOCKED** / `COLLECTOR_FAILURE`. No Phase 3D-E acceptance criterion for a
`VERIFIED` payload or geometry was met, so no allowlisted phone action was
attempted.

### Protected gate lifecycle

Authoritative gate SHA-256 (unchanged):
`F8EB6363DE56373EE346FE093230D9B6D990D5244578C2AA447F39AD50612E0A`.

Gate open, through `scripts\phone-gate.ps1 -Action open` only:

```text
12:55:03 device verified serial=QCAENF75C65P8SPB model=CPH1938 android=11
12:55:04 PhoneBox agent already listening on 127.0.0.1:8765
12:55:04 Iriun Webcam already running
12:55:04 scrcpy started pid=4748 args=--serial QCAENF75C65P8SPB --new-display --no-audio --stay-awake --no-vd-destroy-content
12:55:07 GATE OPEN display=11 scrcpy_pid=4748 adb_child_pid=18048 scid=755dcba5
```

Positive discovery, with no display `0` fallback:

```text
DisplayDeviceInfo{"scrcpy", displayId 11, type VIRTUAL, state ON,
uniqueId "virtual:com.android.shell,2000,scrcpy,0", size 1080x2340}
scrcpy host PID 4748; ADB child PID 18048 PPID 4748; shared ADB server PID 15204
```

A benign clock was launched on display `11` through the existing `am start
--display 11` path, and a real window was observed with `mDisplayId=11`.
`uiautomator dump --display 11` metadata diagnostics were used only as a
sanity check and were never promoted to `VERIFIED` geometry. Any temporary XML
was removed.

Gate close, through the same protected script only:

```text
13:17:02 device verified serial=QCAENF75C65P8SPB model=CPH1938 android=11
13:17:03 loaded state lifecycle_status=open display=11 scid=755dcba5
13:17:03 graceful CloseMainWindow on scrcpy pid=4748 result=True
13:17:04 WARN: ADB child changed before termination; refusing to stop it
13:17:04 WARN: scrcpy host changed before termination; refusing to stop it
13:17:05 GATE CLOSED display=11 scid=755dcba5 state-removed=True
close_exit=0
```

Post-close verification at 13:17:13–13:17:14:

```text
hidden-display= scrcpy-hosts=0 scrcpy-adb-children=0 scid= state=(none)
state_file_exists=False
pid4748=False
pid18048=False
scrcpy processes=none; owned ADB child=none
shared-adb-server-pid=15204
phonebox-agent(8765)=True iriun=True
stay-on-while-charging=7
DisplayDeviceInfo entries: only Built-in Screen (display 0); display 11 absent
```

The shared ADB server, PhoneBox, Iriun, and physical display `0` were not
changed.

### Collector bridge fix and rebuilt artifacts

The raw app stdout/FD path was shown not to be the ADB instrumentation status
channel (`stdout_bytes=99`, `has_json_start=False`). The existing collector now
creates a flagged `UiAutomation`, and the existing instrumentation test emits
one bounded payload through
`InstrumentationRegistry.getInstrumentation().sendStatus(42, status)` with key
`alan_collector_payload`. Speculative hidden-API reflection was removed. The
status-channel probe produced `stdout_bytes=535`, `has_json_start=True`,
`has_json_end=True`.

The official offline wrapper build succeeded:

```text
.\gradlew.bat --offline assembleDebug assembleDebugAndroidTest --no-daemon
BUILD SUCCESSFUL
```

Final installed APKs:

```text
app:        size=23665    sha256=545866C34AFD69B2E7798E63089C7D71C38B2A4C71431677E7FB05FEA678E541
androidTest size=3012793  sha256=E75DAE45EF66F06E34661AFD4364892BA1CE08866EE389A61A67FBE44591BBAB
adb -s QCAENF75C65P8SPB install -r: both Success, exit 0
```

### Physical payload result

An unmodified `PhoneTransport.capture_collector_snapshot()` call received a
correlated payload:

```text
correlation_id=obs_b50b5f17564b
stage=health_snapshot
ok=true
transport_closed=true
display_id=11
transport_display_width=1080
transport_display_height=2340
association_status=UNAVAILABLE
collector_status=NO_TARGET_WINDOWS
diagnostic_window_count=0
element_count=0
observation_count=0
dropped_collector_payloads=0
```

Only bounded status/metadata fields are recorded here. No raw payload,
hierarchy, or accessibility text was logged. The collector's own association
remained `UNAVAILABLE` with no target windows; therefore no `VERIFIED` payload,
no actionable geometry, and no grounded action exist.

A hidden `Instrumentation.createUiAutomation(...)` factory is absent on this
ROM. A shell-privileged `UiAutomationConnection` was rejected as a
permission-boundary violation and was not pursued. An earlier reflection
experiment briefly saw a window on display `0`; it was not target geometry, was
not used as a fallback, and was removed.

### Final status

Phase 3D-E is **BLOCKED**, failure class `COLLECTOR_FAILURE`. The transport
bridge is fixed and physically demonstrated, but the collector could not see a
target window on the dynamically discovered hidden display. Phase 3D-F remains
blocked because it requires a real `VERIFIED` payload and safe geometry before
any guarded allowlisted action.

## Addendum — root-cause investigation (2026-11-23 13:40–13:45 local)

Historical evidence above is preserved. This addendum refines the failure class
from generic `COLLECTOR_FAILURE` to an evidence-backed root cause.

- The gate was opened through `scripts\phone-gate.ps1` only. Device identity was
  re-verified as `QCAENF75C65P8SPB` / `CPH1938` / Android 11. The dynamically
  discovered hidden display was `12` in this run (the earlier report used `11`);
  no fixed display ID was assumed.
- With `UiAutomation` initialized and `getWindowsOnAllDisplays()` non-null, the
  collector emitted `NO_TARGET_WINDOWS` / `UNAVAILABLE` on 13 instrumented runs.
  `windows_seen` was empty or contained only display-`0` windows; no window ever
  reported `display_id == 12`. Correlation examples:
  `obs_diag_20261123t1341a`, `obs_diag_20261123t1346c`,
  `obs_diag_20261123t1355_0..6`.
- Device metadata showed the hidden display as `type VIRTUAL`, `state ON`,
  `owner com.android.shell (uid 2000)`, `FLAG_PRESENTATION`,
  `FLAG_OWN_CONTENT_ONLY`, `mHasContent=false`, with zero WindowManager and
  activity references to display `12`.
- The first failing layer is therefore Android accessibility/window exposure,
  not Python transport, validation, or queueing. The collector already uses the
  documented cross-application `UiAutomation` API with
  `FLAG_RETRIEVE_INTERACTIVE_WINDOWS`
  (`DisplayAccessibilityCollector.java:221-242`) and correctly fails closed at
  `:334-336`. Android 11 AOSP additionally restricts accessibility tracking to
  valid displays and excludes overlay/private virtual displays not owned by
  System UI; API 30 documents an empty non-null `SparseArray` when no interactive
  windows are retrievable.
- Downstream checks remained sound: validation produced
  `rejection_category=association_unavailable`, `actionable=false`; queue
  acceptance and take both succeeded; no raw text was logged.
- A secondary, non-root-cause defect was reproduced in
  `obs_diag_20261123t1355_6`: a display-`0` window reported
  `window_type=-1`, which `describeWindow()` does not sanitize
  (`DisplayAccessibilityCollector.java:369-380`) and Python rejects as
  `malformed_payload` (`phone_display_collector.py:398-403`). Recommended
  follow-up: clamp negative diagnostic ID/type values to `0` and add a focused
  test. It was not applied because it cannot create target geometry.
- Repair requires creating/populating a window on the hidden display, which
  would need an app launch or phone interaction outside the authorization.
  Display-`0` fallback, shell hierarchy, hidden APIs, reflection, and
  shell-privileged `UiAutomationConnection` remain rejected.

Current classification: **BLOCKED — `NO_TARGET_CONTENT` / `AUTHORIZATION_BLOCKED`**.
No `association_status=VERIFIED` payload and no actionable geometry were
obtained; Phase 3D-F remains blocked. The gate was closed and cleanup verified:
hidden display empty, no owned scrcpy/ADB child processes, display `0` only,
PhoneBox/Iriun and shared ADB preserved. Focused tests after cleanup: gate
Pester `36/36`; collector/transport pytest `76 passed, 24 subtests passed`.
