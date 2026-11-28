# Phase 3D-D Implementation Report — Collector-to-Python Transport Bridge

Date: 2026-11-22  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Pinned device: `QCAENF75C65P8SPB`

## Scope

Phase 3D-D adds a source-only, ADB-mediated bridge between Alan's existing
Android display collector source and the existing Python collector intake. It
stops at source implementation plus mocked tests.

This phase did **not**:

- query, connect to, or modify the physical device;
- execute ADB, Gradle, an APK build, an install, or instrumentation;
- change permissions, accessibility settings, display state, or the gate;
- modify PhoneBox, Iriun, or scrcpy configuration;
- enable autonomy or add any action type;
- add a network server or a second transport.

The design remains a local USB/ADB bridge through the one existing
`PhoneTransport` instance.

## Architecture reused

The bridge deliberately reuses the seams established in earlier phases:

- `PhoneTransport` is still the only ADB boundary.
- `require_display()` still discovers a positive, non-physical scrcpy display at
  call time. Display `0` is never used and IDs are never cached.
- `submit_collector_payload()` / `take_collector_payload()` from Phase 3D-C
  remain the only intake queue. They are unchanged in kind; this phase adds
  caller-supplied identity assertions.
- `phone_display_collector.validate_payload()` remains the sole payload
  validator. The bridge adds wire framing, credential-field screening, and
  identity checks around it, not a second validator.
- `PhoneTaskExecutor` remains the sole action executor. The bridge only fills an
  empty observation cycle; it does not grant actions.
- `runtime.build_runtime()` still passes the exact `PhoneTools.transport`
  instance into the executor.
- Collector hierarchy remains authoritative. Shell `phone.ui_tree` remains
  non-authoritative and is never promoted to `VERIFIED`.

## Python bridge design

### 1. Fixed invocation

`PhoneTransport.capture_collector_snapshot()` builds one fixed argv array:

```text
<adb> -s QCAENF75C65P8SPB exec-out am instrument -w \
  -e correlation_id obs_... \
  -e display_id <dynamically discovered positive ID> \
  -e class com.alan.phone.displaycollector.DisplayCollectorInstrumentationTest#collect \
  com.alan.phone.displaycollector.test/androidx.test.runner.AndroidJUnitRunner
```

Every call passes `shell=False`. The mocked suite asserts that **every** ADB
invocation starts with `[adb, "-s", "QCAENF75C65P8SPB"]`, including preflight,
display discovery, and instrumentation.

A correlation ID is minted in Python with `_collector_correlation()` and must
match `^obs_[A-Za-z0-9_-]{1,116}$`. The caller may supply one, but it is held to
the same shape.

### 2. Wire framing and parsing

The Android host emits one single-line JSON object between:

```text
__ALAN_COLLECTOR_JSON__<JSON>__ALAN_COLLECTOR_END__
```

`_extract_collector_json()`:

- discards all instrumentation status/diagnostic text;
- accepts exactly one start and one end marker;
- rejects embedded newlines, duplicate markers, missing payload, and incomplete
  payload with fixed safe categories;
- bounds total instrument output before parsing.

The payload is decoded as UTF-8 and parsed with `json.loads()`. Parse failures,
non-object payloads, and oversized payloads fail closed through the existing
validator categories.

### 3. Identity and queue safety

Before intake, the bridge rejects named credential fields with a bounded,
depth-limited scan. Boolean `password` flags emitted by the collector are
allowed; any string value under a credential-like key is rejected with
`credential_leakage` and never echoed.

`submit_collector_payload()` now accepts:

- `expected_correlation_id`
- `expected_display_id`

A payload for another observation or another display cannot enter the queue.
The existing four-payload ceiling is checked before any instrumentation runs, so
a full queue produces `collector_queue_full` without touching ADB.

### 4. Status projection

`capture_collector_snapshot()` returns exactly:

```python
{"ok": True, "correlation_id": ..., "display_id": ..., "actionable": ...}
```

Raw stdout, stderr, instrumentation text, hierarchy text, screen text, and
credential values are never returned, logged, or embedded in an exception.

### 5. Bounded categories

New fixed categories are `serial_mismatch`, `collector_unavailable`,
`collector_no_output`, `collector_crash`, `collector_queue_full`, and
`credential_leakage`. Validator categories such as `invalid_protocol`,
`malformed_payload`, `payload_too_large`, `correlation_mismatch`,
`association_conflict`, and `stale_observation` are accepted by the executor's
category allowlist. Unknown text still degrades to `tool_error`; no raw device
text becomes a category.

`PhoneSerialMismatch` is distinct from the generic authorization error so an
unexpected serial cannot be mislabeled. It still refuses the operation.

### 6. Disabled-by-default executor trigger

`PhoneSettings.collector_bridge_enabled` defaults to `False` and is clamped as
a boolean through the config overlay. `PhoneSettings.collector_timeout` defaults
to `15.0` seconds and is bounded to `1.0–30.0` seconds in both programmatic
construction and config loading.

`PhoneTaskExecutor._observe()` calls `capture_collector_snapshot()` only when:

- a collector transport is supplied;
- the validated queue is empty; and
- `collector_bridge_enabled` is true.

This changes only how an observation is obtained. It does not change
`AUTONOMOUS_ACTIONS`, which remains exactly:

```text
phone.tap, phone.swipe, phone.open_app, phone.back, phone.key
```

`phone.text`, `phone.home`, non-BACK keys, and `phone.locate` remain unavailable.
`config/settings.toml` still has no `[phone]` section, and
`autonomy_enabled` remains `False`.

## Android source scaffolding

The following source-only files were added under
`android/display-collector/`:

- `settings.gradle`
- `build.gradle`
- `gradle.properties`
- `gradlew`, `gradlew.bat`
- `gradle/wrapper/gradle-wrapper.jar`
- `gradle/wrapper/gradle-wrapper.properties`
- `app/build.gradle`
- `app/src/main/AndroidManifest.xml`
- `app/src/androidTest/java/com/alan/phone/displaycollector/DisplayCollectorInstrumentationTest.java`
- `.gitignore`

The app module reuses the existing Phase 3D-B collector source via
`java.srcDirs += ["../src/main/java"]`. It targets `minSdk 30` and `compileSdk
34` and declares only the fixed `AndroidJUnitRunner`.

The instrumentation host:

- requires an `obs_`-prefixed correlation ID;
- requires a caller-supplied positive display ID;
- calls the existing `DisplayAccessibilityCollector.collectJson()`;
- prints exactly one sentinel-delimited JSON line;
- performs no shell hierarchy dump and no UI action.

The existing collector comment was updated to state that Phase 3D-D adds
source-only Gradle/instrumentation scaffolding and that physical validation
remains separately approval-controlled. No Gradle command was run.

## Test matrix

### RED baseline

```text
$env:PYTHONPATH='src'
python -m pytest tests/test_phase_3d_d_transport_bridge.py -q --tb=no
```

Result: `50 failed, 3 passed in 0.54s`, exit `1`.

One harness expectation was corrected before implementation to match the
existing two-observation executor contract (pre-action grounding and
post-action verification), and payload helpers were corrected to propagate the
nested hierarchy correlation ID. No production failure was hidden.

### GREEN verification

| Command | Result |
| --- | --- |
| `python -m pytest tests/test_phase_3d_d_transport_bridge.py -q --tb=short` | `29 passed, 24 subtests passed in 0.56s` |
| `python -m compileall -q src/alan` | exit `0`, no output |
| Combined transport/collector/executor regression run | `213 passed, 24 subtests passed in 1.83s` |

The combined run covered this suite plus Phase 3D-C, Phase 3D-B, and the phone
transport, grounding, autonomy, display-collector, and phone tool regressions.

### Required cases

| Required case | Test |
| --- | --- |
| Successful invocation / fixed argv | `test_snapshot_preflights_pinned_device_discovers_display_and_invokes_fixed_argv` |
| Valid JSON intake | `test_successful_snapshot_enqueues_only_validated_payload` |
| Malformed JSON | `test_malformed_json_is_rejected` |
| Missing output | `test_missing_output_is_rejected` |
| Oversized output | `test_oversized_output_is_rejected` |
| Timeout / process kill | `test_timeout_kills_the_instrumentation_process` |
| Device disconnected | `test_disconnected_device_is_rejected` |
| Wrong serial | `test_wrong_serial_is_rejected_with_its_own_category` |
| Wrong protocol | `test_wrong_protocol_version_is_rejected` |
| Correlation mismatch | `test_correlation_mismatch_is_rejected` |
| Conflicting display IDs | `test_conflicting_display_ids_are_rejected` |
| Stale observations | `test_stale_observation_is_rejected` |
| Collector unavailable | `test_collector_unavailable_is_rejected` |
| Collector crash | `test_collector_crash_is_rejected` |
| Queue overflow | `test_full_queue_is_rejected_without_running_instrumentation` |
| No text/credential exposure | `test_raw_output_and_payload_text_are_never_exposed`, `test_credential_named_fields_are_rejected_before_validation` |

Additional tests cover expected identity arguments, correlation/display
mismatch at intake, the exact status key set, disabled-by-default config,
existing queued-payload reuse, unchanged action allowlist, fixed category
acceptance, and Android scaffolding shape.

## Files changed for Phase 3D-D

### Production and source

- `src/alan/tools/phone_transport.py` — bridge invocation, framing, output and
  credential gates, identity assertions, serial category, bounded timeout.
- `src/alan/tools/phone_autonomy.py` — disabled-by-default bridge trigger and
  fixed category allowlist.
- `src/alan/config.py` — `collector_timeout` and `collector_bridge_enabled`,
  bounded and default-safe.
- `src/alan/runtime.py` — passes `collector_timeout` into the single transport.
- `src/alan/tools/phone.py` — passes `collector_timeout` when `PhoneTools` owns
  the transport.
- `android/display-collector/**` — source-only Gradle/manifest/wrapper/
  instrumentation scaffolding and collector comment update.

### Tests and docs

- `tests/test_phase_3d_d_transport_bridge.py` — new 29-test mocked suite.
- `docs/PHASE_3D_D_TRANSPORT_BRIDGE_REPORT.md` — this report.
- `docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md` — progress and approval
  roadmap.

## Repository and safety status

- Branch remained `python-core`; HEAD remained `4d97325`.
- Nothing was staged, committed, pushed, merged, reset, or reverted.
- No unrelated dirty file was overwritten or deleted.
- `scripts/phone-gate.ps1` was not changed or executed.
- No ADB, build, install, instrumentation, permission, display, PhoneBox, Iriun,
  or gate operation occurred.
- No `local.properties` or build output was added.

## Physical validation remains blocked

Phase 3D-E and Phase 3D-F are **not started**. Building or installing the APK,
running instrumentation, changing permissions or accessibility settings,
touching the physical display, changing PhoneBox/Iriun, or opening/closing the
gate all require separate explicit physical approval.

If approved validation cannot establish a reliable, positive, non-physical
display association, the correct outcome is to stop and document the blocker.
No shell hierarchy may be manufactured into `VERIFIED`, and no display ID may be
assumed constant.
