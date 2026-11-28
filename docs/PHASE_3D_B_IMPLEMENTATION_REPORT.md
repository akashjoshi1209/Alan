# Phase 3D-B — Display-Scoped Accessibility Collector Report

Date: 2026-11-22  
Scope: add a source-only Android 11 display-scoped accessibility collector, a fail-closed Python validation/integration boundary, and mocked tests that feed the existing phone-grounding resolver without changing the transport, permission, vision, routing, or autonomy architecture.

## Scope and constraints

- Phase 3D-A work and all other unrelated working-tree changes were preserved in place. Nothing was reset, reverted, staged, committed, pushed, or merged.
- No ADB command was invoked. No APK was installed, no instrumentation was run, no Android project was built, no accessibility setting or permission was changed, and no phone/physical/virtual display or app was manipulated.
- PhoneBox and Iriun were not touched. `scripts/phone-gate.ps1` was not changed.
- Autonomy was not enabled. `phone.autonomy_enabled` remains unset in `config/settings.toml`, so the existing `False` default in `src/alan/config.py` still applies. No tap, swipe, text, key, app-open, message, purchase, payment, account, credential, or permission-bypass action was enabled or executed.
- The collector is intentionally source-only. It is not wired into Gradle and was not compiled or run on a device.
- All automated evidence is mock-only. It proves the Python contract and the existing grounding seam; it does not prove real Android hidden-display association.

## Architecture findings reused

- The repository has no Android project, Gradle module, or instrumentation host. A minimal reference source tree was therefore added under `android/display-collector` with no build wiring.
- `src/alan/tools/phone_transport.py::ui_hierarchy()` still uses the fixed shell command `uiautomator dump /sdcard/alan_grounding_ui.xml`, emits `display_association = "unverified_by_command"`, and has no documented way to select a non-default Android 11 display. Phase 3C.1 already established that this cannot prove hidden-display origin.
- `src/alan/tools/phone_autonomy.py::_observe()` already mints one `obs_...` correlation ID and passes it through state, hierarchy, and screenshot observation. Phase 3D-B reuses that seam; it does not introduce a second correlation mechanism.
- `src/alan/tools/phone_grounding.py::GroundingResolver` already gates actionable geometry on `display_association == "verified"` plus a positive `associated_display_id` equal to `bundle.display_id`. Phase 3D-B feeds that existing gate through the existing `ObservationBundle`; it does not change the resolver.
- No second `PhoneTransport`, `PhoneTools`, `PhoneGrounding`, `VisionEngine`, `ModelRouter`, or permission framework was introduced.

## Android API and compatibility review

Official Android reference pages were checked for the target platform:

- `Instrumentation.getUiAutomation()` is the supported in-process entry point; the flags overload arrived in API 24. The collector uses the no-argument form and then sets flags explicitly.
- `UiAutomation.getWindowsOnAllDisplays()` was added in API 30 and returns a `SparseArray<AccessibilityWindowInfo>` keyed by display ID. The collector consumes `SparseArray.valueAt()` and still trusts each window's own `getDisplayId()` as the authoritative display identity.
- `UiAutomation.FLAG_RETRIEVE_INTERACTIVE_WINDOWS` is required to retrieve interactive windows and is used with `getFlags()`/`setFlags()`, restored in `finally`.
- `AccessibilityWindowInfo.getDisplayId()` was added in API 30. `getRoot()`, `getId()`, `getType()`, `getBounds(Rect)`, and `recycle()` provide the window identity, bounds, and bounded hierarchy root.
- `DisplayManager.getDisplay(int)` and `Display.getRealMetrics()` provide dimensions for the caller-supplied display ID.
- Android 11 is API 30, so the required display-aware APIs exist. On older APIs the collector returns `UNSUPPORTED_API` and the Python boundary rejects or marks the payload diagnostic; there is no physical display `0` fallback and no fabricated display/window metadata.

Because the Java source was not compiled or installed, the API usage was reviewed against the official reference only. Runtime compatibility remains part of the separate physical validation requirement below.

## Files created

### Android source-only collector

`android/display-collector/src/main/java/com/alan/phone/displaycollector/DisplayAccessibilityCollector.java`

- Read-only collector. It obtains `UiAutomation` from an `Instrumentation` supplied by a future approved host.
- Enumerates all displays via `getWindowsOnAllDisplays()`, records every visible window as a diagnostic `windows_seen` entry, and builds observations only for windows whose `getDisplayId()` equals the caller's positive expected display ID.
- Reads dimensions from `DisplayManager` for that exact display and records `display_metrics_source = "DisplayManager"`.
- Uses `Instrumentation.getUiAutomation()`, `FLAG_RETRIEVE_INTERACTIVE_WINDOWS`, `AccessibilityWindowInfo.getDisplayId()`, and `AccessibilityWindowInfo.getRoot()` as required.
- Bounds output to 64 windows, 500 nodes, depth 20, 120-character text, 200-character fields, and 2 MB JSON.
- Redacts password text, blanks sensitive screens, recycles windows/nodes, restores original UI automation flags, and maps device-side exceptions to fixed status strings without leaking text.
- Diagnostic statuses include `UNSUPPORTED_API`, `DISPLAY_UNAVAILABLE`, `UI_AUTOMATION_UNAVAILABLE`, `UI_AUTOMATION_FLAGS_UNAVAILABLE`, `WINDOWS_UNAVAILABLE`, `NO_TARGET_WINDOWS`, `MISSING_ROOT`, `WINDOW_DISAPPEARED`, `BLOCKED_SENSITIVE_SCREEN`, `LIMIT_EXCEEDED`, `INCOMPLETE`, and `ERROR`.
- Disappeared/invalid diagnostic observations use non-negative sentinel IDs so the Python validator can consume them as diagnostic payloads instead of malformed records.

### Python validation and integration boundary

`src/alan/tools/phone_display_collector.py`

- Validates JSON from the collector and converts it to the existing `ObservationBundle` through `ValidatedCollectorPayload.to_observation_bundle()`.
- Enforces protocol version 1, `obs_...` correlation, expected correlation/display IDs when supplied, positive non-physical display ID, timezone-aware fresh timestamps, a hard 1–10 second freshness window, and trustworthy `DisplayManager` dimensions.
- Validates envelope and per-observation `association_status`/`collector_status`, `windows_seen`, bounded hierarchy shape, node count, depth, field lengths, element bounds, and payload size.
- Merges observations into a resolver-compatible hierarchy. Only an actionable payload gets `display_association = "verified"` and `associated_display_id`; all other payloads are diagnostic and have every element `bounds` set to `None`.
- Uses a fixed rejection vocabulary and never includes raw accessibility text in an exception.
- Does not start ADB, install anything, call a model, capture a screenshot, change settings, or create a second transport/grounding engine.

### Tests

`tests/tools/test_phone_display_collector.py` — 20 unique mocked cases.

`tests/test_phase_3d_b_display_collector.py` — root-level discovery entry point that re-exports the same suite alongside the other phase-level tests. Running both paths intentionally executes the 20 cases twice (40 test results).

Coverage includes:

- multiple displays and a hidden virtual display
- unsupported API with no observations
- missing roots and disappearing windows as diagnostic-only
- invalid display IDs and invalid metrics source
- conflicting hierarchy metadata
- stale observations and correlation mismatch at envelope and observation levels
- invalid protocol, malformed JSON, oversized payload, and oversized hierarchy
- out-of-bounds elements
- password redaction and sensitive-payment-screen blocking
- unverified observations with no coordinates and blocked grounding
- verified bounded candidates that resolve to `VALIDATED`
- JSON string and dict inputs producing the same validated result

## Data contract

The collector emits one envelope containing:

| Field | Meaning |
|---|---|
| `protocol_version` | Must equal `1` on envelope and every observation. |
| `correlation_id` | Existing `obs_...` value from the current observation cycle. |
| `captured_at` | Timezone-aware ISO timestamp. |
| `display_id` | Positive Android display ID supplied by the caller; never defaults to physical display `0`. |
| `display_width`, `display_height` | Positive dimensions from `DisplayManager` for `display_id`. |
| `display_metrics_source` | Must equal `DisplayManager`. |
| `windows_seen` | Bounded diagnostic list of display ID, window ID, type, and root availability. |
| `observations` | Per-window observations for the target display only. |
| `association_status` | `VERIFIED`, `UNVERIFIED`, `CONFLICT`, or `UNAVAILABLE`. |
| `collector_status` | Fixed collector condition string. |

Each observation carries the required fields `protocol_version`, `correlation_id`, `captured_at`, `display_id`, `window_id`, `window_type`, `window_bounds`, `hierarchy`, `association_status`, and `collector_status`, plus matching `display_width`/`display_height`. The hierarchy carries `display_id`, `correlation_id`, `captured_at`, `node_count`, `truncated`, and `root` or an empty diagnostic root.

The Python output adds `windows_seen`, `association_status`, `collector_status`, `rejection_category`, and `actionable`, plus a resolver-ready hierarchy with `kind`, `display_association`, `elements`, `count`, `window_count`, and — only when actionable — `associated_display_id`.

## Association verification

A payload is actionable only when all of the following hold:

1. Protocol, correlation, expected display identity, metrics source, timestamps, freshness, and bounds checks pass.
2. Envelope and observation statuses are both `VERIFIED`/`OK` with no blocking collector condition.
3. At least one hierarchy element exists.
4. Hierarchy metadata does not conflict with the envelope display or correlation IDs.
5. No sensitive screen, password field, missing root, disappearing window, oversized hierarchy, malformed node, or invalid/out-of-bounds geometry is present.

Only then does the validator emit the existing verified token and matching positive `associated_display_id`. Otherwise `display_association` is `conflict`, `unavailable`, or `unverified`, all element bounds are removed, and the existing resolver blocks actionable geometry. A verified single clickable structural match can still produce `VALIDATED` bounds/center through the unchanged `GroundingResolver`; unverified matches remain diagnostic-only with redacted text and no coordinates.

## Security controls

- No raw text appears in rejection categories or exception messages.
- Text, descriptions, resource IDs, class names, depth, node count, observation count, window count, and total JSON size are bounded.
- Password text is blanked before payload construction and again on the Python side; password/sensitive screens are rejected.
- Sensitive-screen matching covers banking, payments, credentials, passwords, OTPs, private messages, posting/sharing, install/uninstall, permissions, login/auth, and account terms.
- Invalid protocol, correlation mismatch, stale/incomplete data, display conflict, invalid bounds, oversized/malformed hierarchy, missing roots, disappearing windows, unsupported APIs, and collector errors fail closed.
- The collector performs no input injection, screenshot capture, network call, file write, or UI action.
- The Python boundary performs no device action and makes no model call.

## Test commands and results

All commands were run from `C:\work\Alan` using the system Python with `PYTHONPATH=src`.

### Syntax check

```powershell
$env:PYTHONPATH='src'; python -m compileall -q src/alan
```

Result: exit 0, no output.

### Phase 3D-B mocked tests

```powershell
$env:PYTHONPATH='src'; python -m unittest tests.test_phase_3d_b_display_collector tests.tools.test_phone_display_collector -v
```

Result: `Ran 40 tests ... OK` — 20 unique cases executed through both the root entry point and the canonical `tests/tools` module. No failures or errors.

### Focused phone and Phase 3D-A regression suite

```powershell
$env:PYTHONPATH='src'; python -m unittest tests.tools.test_phone_transport tests.tools.test_phone_grounding tests.tools.test_phone_autonomy tests.tools.test_phone tests.tools.test_phone_display_collector tests.test_phase_3d_a_vision
```

Result: `Ran 163 tests ... OK` — no failures or errors.

No build, install, instrumentation run, or device command was included in these checks.

## Limitations

- The Java collector is source-only: it was not compiled, deployed, or run. Textual review confirms the `SparseArray` API shape and non-negative diagnostic sentinels, but runtime behavior remains unverified.
- No real Android window, root node, display ID, or `DisplayManager` metric was observed in this phase.
- The Python validator trusts the collector's `VERIFIED` status only after cross-checking the envelope, observation, hierarchy metadata, dimensions, timestamps, bounds, and status combination; it cannot independently prove that an external payload came from the device.
- The mocked tests prove fail-closed logic and resolver integration, not real hidden-display association or real tapping.
- Existing unrelated test failures from prior phases are outside this phase; no legacy test file was edited to make them pass.

## Physical validation still required

Real validation requires separate explicit approval. Any future ADB invocation must use `-s QCAENF75C65P8SPB` and no other device. The validation must:

1. Use an approved instrumentation host on the Android 11 / API 30 target and obtain `UiAutomation` through `Instrumentation.getUiAutomation()`.
2. Dynamically discover the hidden/scrcpy display ID and pass only that positive ID to the collector.
3. Confirm `getWindowsOnAllDisplays()` returns windows with real `AccessibilityWindowInfo.getDisplayId()` values matching the expected hidden display, with non-null roots.
4. Confirm `DisplayManager` dimensions match the display targeted by the collector and that no physical display `0` fallback occurs.
5. Confirm diagnostic windows from other displays never contribute bounds.
6. Confirm sensitive/password screens, missing roots, disappearing windows, stale cycles, and correlation mismatches remain blocked.
7. Confirm the existing resolver reaches `VALIDATED` only for a verified single clickable match and never for unverified evidence.
8. Keep autonomy disabled throughout; do not enable taps, swipes, messaging, purchasing, payments, account actions, credential entry, or permission bypass.

Until those steps are approved and performed, this phase makes no claim that a real hidden-display hierarchy was collected or that grounded action is safe.

## Git and completion confirmation

- `git diff --cached --stat` produced no output: nothing is staged.
- No commit, push, merge, reset, revert, or checkout was performed.
- `git status --short` still shows the broad pre-existing unrelated working-tree changes; they were preserved.
- The Phase 3D-B files are new untracked paths: `android/`, `src/alan/tools/phone_display_collector.py`, `tests/tools/test_phone_display_collector.py`, `tests/test_phase_3d_b_display_collector.py`, and this report.
- No device interaction, helper install, APK, build, accessibility setting change, permission grant, PhoneBox/Iriun change, gate change, or autonomy enablement occurred.
- Phase 3D-B stops here. No Phase 3D-C work or physical validation was started.
