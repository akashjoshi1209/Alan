# Phase B — Android Display Collector Build Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Baseline HEAD: `4d9732598e4bcbe264067a0dd5a0d4321752c562`  
Status: `SOURCE_COMPLETE`

## Scope

This report covers source correction and local compilation of the Android
display collector only. It does **not** cover APK installation, instrumentation,
screen capture, display association, or any physical phone action. No physical
phase is marked `COMPLETE`.

## Defects corrected

The first successful distribution fetch exposed concrete compile defects in the
new collector scaffolding. These were fixed against public Android APIs only:

- `AndroidManifest.xml`: moved `<instrumentation>` out of `<application>` and
  made it a sibling manifest element.
- `DisplayAccessibilityCollector.java`:
  - replaced non-public `UiAutomation.getFlags()`, `setFlags(int)`, and
    `FLAG_RETRIEVE_INTERACTIVE_WINDOWS` with
    `AccessibilityServiceInfo.flags`, `FLAG_RETRIEVE_INTERACTIVE_WINDOWS`, and
    `UiAutomation.setServiceInfo(...)`;
  - changed window enumeration to the documented
    `SparseArray<List<AccessibilityWindowInfo>>` shape;
  - flattened observed windows into the existing bounded `windows_seen` array;
  - replaced `AccessibilityWindowInfo.getBounds(Rect)` with the public
    `getBoundsInScreen(Rect)`;
  - removed hidden/non-public `AccessibilityNodeInfo.isRecycled()` checks;
  - wrapped fixed-key `JSONObject.put(...)` calls so an unexpected value cannot
    abort the whole bounded payload.
- Build comments were updated to state that the module is buildable with the
  pinned official wrapper while physical execution remains approval-controlled.

No Gradle version, wrapper URL, dependency, SDK path, or build tool was
substituted to bypass a failure.

## Authoritative API evidence

`javap` against `C:\Users\joshi\tools\android-sdk\platforms\android-34\android.jar`
and official Android documentation confirmed:

- `UiAutomation.getWindowsOnAllDisplays()` returns
  `SparseArray<List<AccessibilityWindowInfo>>`;
- `UiAutomation.getServiceInfo()` and `setServiceInfo(...)` are public;
- `UiAutomation` has no `getFlags()`, `setFlags(int)`, or
  `FLAG_RETRIEVE_INTERACTIVE_WINDOWS`;
- `AccessibilityServiceInfo.flags` and
  `FLAG_RETRIEVE_INTERACTIVE_WINDOWS` are public;
- `AccessibilityWindowInfo.getBoundsInScreen(Rect)` is public;
- `AccessibilityNodeInfo` has no public `isRecycled()` in this API surface.

## Build evidence

Initial authorized wrapper attempt failed while downloading Gradle 8.7:

```text
Downloading https://services.gradle.org/distributions/gradle-8.7-bin.zip failed: timeout
java.net.SocketTimeoutException: Connect timed out
gradle_exit=1
```

Classification: `ENVIRONMENT_FAILURE`. No substitution was attempted. A HEAD
request then returned `status=200 length=134184980`, and a subsequent retry with
the same official wrapper downloaded the declared distribution.

Final command:

```text
.\gradlew.bat --no-daemon :app:assembleDebug :app:assembleDebugAndroidTest
```

Final result:

```text
BUILD SUCCESSFUL in 8s
57 actionable tasks: 2 executed, 55 up-to-date
```

Logs:

- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_gradle_retry.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_gradle_after_manifest_fix.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_gradle_public_api_fix.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_gradle_json_fix.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_gradle_final.log`

The SDK XML version warning from the newer command-line tools is non-fatal and
appears in the successful build log.

## Artifacts

| Artifact | Bytes | SHA-256 |
| --- | ---: | --- |
| `app/build/outputs/apk/debug/app-debug.apk` | 23,665 | `DE803A6E5550BEC470B0DCCA2A2DBB2B1697ABBAB8FFEC025D8C6D95974E1D20` |
| `app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk` | 3,010,117 | `EAE7F9E20F788AA4A0CB8A0F82A009C57FC6B05DD5465FF802C45D4CCDDE3726` |

AAPT verification:

- debug package: `com.alan.phone.displaycollector`, `minSdk=30`,
  `targetSdk=34`, compile SDK 34;
- androidTest package: `com.alan.phone.displaycollector.test`, `minSdk=30`,
  `targetSdk=34`;
- test manifest instrumentation:
  `androidx.test.runner.AndroidJUnitRunner`,
  `targetPackage=com.alan.phone.displaycollector`.

## Host-side contract verification

```text
python -m pytest -q tests/test_phase_3d_c_collector_pipeline.py \
  tests/tools/test_phone_display_collector.py \
  tests/test_phase_3d_d_transport_bridge.py
76 passed, 24 subtests passed in 1.22s
```

Log:
`C:\Users\joshi\AppData\Local\Temp\opencode\alan_phaseB_targeted_tests.log`.

## Boundaries observed

- No APK was installed.
- No instrumentation was run.
- No ADB command was issued during this build work.
- No screenshot or collector payload was obtained.
- No gate command other than the previously authorized `-Action status` was run.
- No camera, PhoneBox, Iriun, permission, display, or configuration change was
  made.
- No file was staged, committed, pushed, merged, reset, cleaned, reverted, or
  rewritten.
