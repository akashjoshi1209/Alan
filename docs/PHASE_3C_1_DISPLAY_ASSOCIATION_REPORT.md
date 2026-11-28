# Phase 3C.1 — Display Association & Grounding Evidence Report

Date: 2026-11-22  
Scope: read-only investigation plus the minimum file changes needed to stop unverified structural evidence from producing actionable hidden-display geometry.

## Scope and constraints

- Target device context only: OPPO A9 2020 / `CPH1938` / Android 11 / ADB serial `QCAENF75C65P8SPB`.
- No physical-device interaction, helper-app install, phone setting change, commit, autonomy enablement, grounded tap/swipe execution, planner/orchestrator change, phone gate change, or permission-policy change was performed.
- Implementation reuses the existing `GroundingResolver`, `VisionGroundingAdapter`, `PhoneTransport`, `ToolRegistry`, and `PermissionGate`. No new router, vision engine, or transport was introduced.
- Automated evidence is mock-only. No claim is made that a real vision model, real screenshot, or real hidden-display hierarchy was verified on the device.

## Android 11 API findings

Official Android documentation was fetched directly:

- `AccessibilityWindowInfo.getDisplayId()` was added in API 30 and returns the display containing the window. `getRoot()`/`getRoot(int)` return the root accessibility node; the no-argument form dates to API 21. Source: <https://developer.android.com/reference/android/view/accessibility/AccessibilityWindowInfo>
- `UiAutomation.getWindowsOnAllDisplays()` was added in API 30 and returns a `SparseArray` keyed by display ID. `UiAutomation.getWindows()` dates to API 21 and is normally the default display. Retrieving interactive windows requires `FLAG_RETRIEVE_INTERACTIVE_WINDOWS`. Source: <https://developer.android.com/reference/android/app/UiAutomation>
- `Instrumentation.getUiAutomation()`/`getUiAutomation(int)` are the supported way to obtain a `UiAutomation` connection; API 24 added the flags overload. Source: <https://developer.android.com/reference/android/app/Instrumentation>
- AndroidX `UiDevice.click(int,int)` is documented as sending a click at the specified **default display** coordinates. Source: <https://developer.android.com/reference/androidx/test/uiautomator/UiDevice>

The target is Android 11 (API 30), so the display-aware APIs above exist in the platform. However, they require an in-process `UiAutomation` connection/instrumentation, not the ADB shell command used by the existing phone transport. `uiautomator dump` writes an XML document for the accessibility hierarchy but the shell command has no documented argument for selecting a non-default display and emits no cryptographic or otherwise authoritative proof of display origin.

## Source evidence in this repository

### Structural channel

`src/alan/tools/phone_transport.py` constructs a fixed command:

- `("shell", "uiautomator", "dump", "/sdcard/alan_grounding_ui.xml")`
- It then reads that path, parses `<hierarchy>` nodes, bounds, text, descriptions, resource IDs, classes, and flags, removes the temp file, and returns `display_association = "unverified_by_command"`.
- Discovering the scrcpy display ID from `dumpsys display` (non-zero ID, no display 0) only identifies the hidden display. Assigning that ID to the returned hierarchy is correlation metadata, not proof that `uiautomator dump` targeted that display.
- `tests/tools/test_phone_transport.py` and `tests/tools/test_phone.py` fake the transport; they verify Alan-side contracts and cannot establish real device behavior.

### Observation correlation

`src/alan/tools/phone_autonomy.py::_observe()` mints one `obs_...` ID and passes it to `phone.state`, `phone.ui_tree`, and `phone.screenshot`. It requires positive display ID/dimensions, matching hierarchy display ID and timestamp window, and valid PNG signature/dimensions. That proves the three results belong to one in-process observation cycle; it does not prove the XML came from the hidden display.

### Router and vision engine

- `src/alan/vision/engine.py::_analyze_frame()` embeds a JPEG as `data:image/jpeg;base64,...` in structured message content and calls `router.route(ModelCategory.VISION, ...)`, then `provider.chat(messages, system=None)`.
- `src/alan/models/router.py::eligible()` treats `supports(ModelCategory.VISION)` as a soft score (`specialist = 0 if provider supports else 10`), not a hard eligibility filter; `candidates[0]` wins and there is no provider failover in `route()`.
- `src/alan/config.py::_PROVIDER_DEFAULTS` declares no provider with the `vision` category by default.
- `src/alan/interfaces/model.py::_Adapted.chat` calls `_redact_messages`, which applies `redact(str(content))`; structured image content would be stringified before reaching an adapted provider.
- `src/alan/llm/cloud.py::AnthropicProvider._split` similarly reads `str(m.get("content",""))`, which does not preserve structured image blocks.
- `VisionConfig.timeout_seconds` is declared but not used in `VisionEngine._analyze_frame()`; `ModelRouter.complete()` also has no timeout enforcement.
- `VISION_MODEL`/`VISION_FALLBACK` are read by the CUA path, not by `runtime.build_router()`.

Consequence: even if the adapter's strict JSON parser behaves correctly under mocks, the repository source does **not** establish that a real screenshot reaches a real vision-capable provider as image data, that an unsupported provider fails closed, or that a response arrives within a bounded time. Mocked model replies are not evidence of real vision capability.

### Sensitive-data handling

`_parse_ui_hierarchy()` blanks password text and descriptions, but the report does not rely on password blanking alone: no raw hierarchy XML, extracted element text, or model prompt/response was logged in this phase. The resolver returns bounded, diagnostic-only candidate identities for unverified structural matches and never emits their geometry.

## Approach evaluation

### Approach A — display-specific structural hierarchy

**Not supported with the existing ADB command.** Android 11 has display-aware APIs, but they require a `UiAutomation` connection obtained through instrumentation/helper code. The current `uiautomator dump` command has no documented display selector and no authoritative display-origin token. Implementing a real helper or changing phone settings was explicitly out of scope.

Decision: structural evidence remains available as diagnostics, but it cannot produce `VALIDATED` geometry until an approved collector supplies a verified association token and matching display ID.

### Approach B — screenshot-only visual grounding

**Not verified as supportable as-is.** The screenshot is display-correlated and dimension-validated at the transport and resolver boundary, and the adapter strictly validates model output, but the live router path does not hard-filter vision capability, default providers do not declare vision support, structured image content appears to be stringified on adapted/Anthropic paths, and timeouts are unused.

Decision: screenshot-only candidates are blocked in this phase. The adapter is retained as a seam for a future approved, capability-enforced implementation.

### Approach C — hybrid grounding

**Not supportable while either channel lacks verified provenance.** Even with a future verified screenshot model, using unverified XML to disambiguate would inherit the XML's display ambiguity; using unverified vision geometry to validate XML would compound two independent unknowns.

Decision: unverified structural and unverified vision channels cannot produce `VALIDATED`. Verified structural single-match geometry is the only actionable path currently permitted by the resolver.

## Remediation implemented

`src/alan/tools/phone_grounding.py`:

1. Added closed rejection categories:
   - `unverified_display_association`
   - `vision_capability_unverified`
2. Added `_association_state()`:
   - `verified` only when `display_association == "verified"` and positive `associated_display_id == bundle.display_id`
   - `conflict` when a verified token names a different display
   - `unverified` for missing, malformed, or legacy `unverified_by_command` metadata
3. Gated `resolve()`:
   - association conflict → `BLOCKED` / `conflicting_evidence`
   - unverified association → `BLOCKED` / `unverified_display_association`, with diagnostic `source="structural_unverified"` candidates, redacted free text, and no bounds/center
   - verified single structural match → `VALIDATED` with independent bounds validation
   - verified multiple matches → `AMBIGUOUS`, no model call, evidence notes `vision_unverified`
   - verified no structural match → `BLOCKED` / `vision_capability_unverified`, no model call
4. Kept `VisionGroundingAdapter` strict validation for future use:
   - requires a PNG observation with validated dimensions
   - converts to JPEG with dimension-validated frame metadata
   - requires strict JSON with at most bounded candidate count
   - validates geometry and confidence
   - ignores fabricated resource IDs/classes
5. Kept `GroundedResult` invariant: `bounds`/`center` only for `VALIDATED`.

No phone transport, router, vision engine, planner, orchestrator, permission gate, or action path was modified.

## Tests

`tests/tools/test_phone_grounding.py` was rewritten as mock-only Phase 3C/3C.1 coverage, including:

- verified single structural match produces geometry
- unverified, missing, malformed, non-positive, and conflicting association metadata fail closed
- unverified association never calls the vision adapter
- verified multi-match is ambiguous without vision
- screenshot-only is blocked without calling the model
- vision adapter strict JSON, geometry, confidence, fabricated-identifier, non-PNG, and candidate-count handling
- stale observation/screenshot, correlation mismatch, display mismatch, missing dimensions, and cycle reuse
- sensitive-screen rejection, invalid target, non-clickable filtering, and no geometry on non-validated results
- structural extraction/password blanking/fixed command checks preserved from Phase 3C

Command run from `C:\work\Alan`:

```powershell
& .venv\Scripts\python.exe -m pytest -q tests/tools/test_phone_grounding.py tests/tools/test_phone_transport.py tests/tools/test_phone.py tests/tools/test_phone_autonomy.py
```

Result: `117 passed in 1.96s` (all four focused suites green).

## Limitations and operator blocker

- No physical-device evidence was collected; all tests are mocks.
- Real vision capability remains unverified end-to-end because of the source-level capability/redaction/timeout gaps listed above.
- Reliable Android 11 display-specific hierarchy requires an approved instrumentation/helper path that can call `UiAutomation.getWindowsOnAllDisplays()` and bind the resulting accessibility window/root to a positive display ID. Installing a helper or changing phone settings is out of scope for Phase 3C.1.
- The resolver accepts a contract-only `display_association = "verified"` token for future approved collectors. No production component currently emits it, so ordinary Phase 3C observations remain diagnostic-only.
- This phase stops before Phase 3D: no grounded tap/swipe, no autonomy enablement, no `phone.text`, no HOME/`KEYCODE_HOME`, and no `phone.locate` execution through an action path.
