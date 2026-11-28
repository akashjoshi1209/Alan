# Phase 3A — Phone UI Grounding Design

Date: 2026-11-22
Project: `C:\work\Alan` (Alan)
Target context: OPPO A9 2020 / CPH1938 / Android 11 / ADB serial `QCAENF75C65P8SPB`
Phase status: **complete, read-only**. No source files were modified. No tests were run. No physical-device actions were performed.

This document separates what the code **actually implements** from what is
**proposed** for later phases. The "design" below is a recommendation, not a
description of current behavior. Where the code does not provide a capability,
the text says `MISSING` rather than implying it exists.

## Status legend

| Label | Meaning |
| --- | --- |
| `IMPLEMENTED` | Confirmed directly in the inspected source. |
| `MISSING` | Searched for and not found in the inspected source. |
| `PROPOSED` | Design recommendation only; not implemented in Phase 3A. |
| `CONSTRAINT` | Existing restriction that must remain in force. |
| `RISK` | Reliability or security concern grounded in the inspected code. |

## 1. Scope

This design covers the phone observation surface that a future UI-grounding
feature would build on:

- screenshot capture and its format/metadata
- the current "UI tree" and what it actually contains
- observation-to-execution flow in `PhoneTaskExecutor`
- display pinning and validation
- the external CUA desktop-grounding subsystem (to contrast, not to reuse)

It explicitly does **not** enable `phone.locate`, add typing/HOME/non-BACK keys,
change the permission gate, or perform any device action. Those remain deferred
or forbidden as described in section 9.

## 2. Files and classes inspected

| File | Classes / symbols inspected |
| --- | --- |
| `src/alan/tools/phone_transport.py` | `PhoneTransport`, `screenshot`, `ui_tree`, `state`, `_parse_display`, `discover_display`, `require_display`, `verify_device`, `tap`, `swipe`, `home`, `key`, `_adb_bytes`, pinned ADB argv. |
| `src/alan/tools/phone.py` | `PhoneTools._build_specs`, `PhoneSafeEventBus`, tool input schemas, `_forbid_control_args`. |
| `src/alan/tools/phone_autonomy.py` | `AUTONOMOUS_ACTIONS`, `OBSERVATION_TOOLS`, `_Observation`, `_observe`, `_sensitive_ui`, `_assert_sensitive_ui`, `_assert_safe_arguments`, `_verified_change`, `_hash_value`, `_hash_file`, `PhoneControl`, `PhoneTaskExecutor`. |
| `src/alan/tools/cua.py` | `_locate_on_screen`, `ground.locate`, `[vision]` settings, desktop grounding calls. |
| `src/alan/config.py` | `PhoneSettings`, pinned serial, `virtual_display_required`, timeouts, `VISION_*` settings. |
| `src/alan/runtime.py` | Phone tool construction and registration, `PhoneControl` operator methods. |
| `tests/tools/test_phone.py`, `tests/tools/test_phone_transport.py`, `tests/tools/test_phone_autonomy.py` | Tool-set assertions, display filtering, verification, restrictions. |

## 3. Current observation capabilities (implemented)

### 3.1 Screenshot capture

`IMPLEMENTED` — `PhoneTransport.screenshot(path=None)` (`phone_transport.py:351-376`):

- command: `adb -s <pinned> exec-out screencap -p -d <display>` (`:355-358`).
  `exec-out` is used instead of `shell` because `shell` allocates a PTY and
  corrupts the PNG stream on Windows (`:353-354`).
- only the first 8 bytes are checked against the PNG signature
  `b"\x89PNG\r\n\x1a\n"`; failure raises
  `PhoneCommandError(..., "screenshot_invalid")` (`:359-360`).
- default path: `DATA_DIR/phone/screenshots/phone-<UTC timestamp>.png`
  (`:362-368`). `DATA_DIR = HOME/"data"` (`config.py:40`).
- returns `{path, display_id, bytes, format}` with `format="png"` (`:371-376`).
- timeout: `PhoneSettings.screenshot_timeout` default `20.0` (`config.py:368`),
  clamped 1-60 (`config.py:965-967`); the registry tool spec caps its timeout at
  30 s (`phone.py:143`).
- the `phone.screenshot` tool schema is empty (`phone.py:170-191`, `:204`), so
  callers cannot supply `path`; the default timestamped path is always used.

`MISSING`: no image dimensions, no full PNG integrity check, no size cap, no
returned timestamp field (only encoded in the filename), no DPI/orientation, no
PNG→JPEG conversion.

### 3.2 The current "UI tree"

`IMPLEMENTED` — `PhoneTransport.ui_tree()` (`phone_transport.py:378-413`):

- command: `adb ... shell dumpsys window windows` (`:380`).
- a block begins on a line containing both `"Window #"` and `"Window{"`
  (`:389`); title is the full `Window{...}` string from
  `Window\{([^}]*)\}` (`:391-393`).
- captured fields per window: **`title`**, **`display_id`** from
  `mDisplayId=(\d+)` (`:400-402`), **`attrs`** from the raw `mAttrs=` string
  truncated to 300 chars (`:403-404`).
- filters to windows whose `display_id` equals the discovered hidden display
  and returns `{kind:"window_tree", display_id, windows: hidden[:50], count}`
  (`:407-413`).

`MISSING`: this is a **window list**, not a view or accessibility tree. There is
no node hierarchy, no `uiautomator dump`, no text/resource-id/class/bounds
extraction, no clickable/focusable/enabled flags, and no element-level
coordinates. The only size information is a raw `mAttrs` string (for example
`(0,0)(1080x1920)` in `tests/tools/test_phone_transport.py:193`) that production
code does not parse.

`RISK`: `windows` is capped at 50 and `attrs` at 300 characters, so a relevant
window beyond those limits is invisible to downstream hashing and checks.

### 3.3 Display discovery and pinning

`IMPLEMENTED` and fail-closed:

- `_parse_display()` (`phone_transport.py:297-315`) matches
  `DisplayInfo\{"scrcpy",\s*displayId\s+(\d+)`, discards ID `0`, raises
  `display_ambiguous` for more than one distinct ID and `display_missing` for
  none.
- `require_display()` (`:323-329`) raises `display_missing` when
  `virtual_display_required` is false — turning the flag off **disables** phone
  operations; it does not enable the physical display.
- `verify_device()` (`:264-290`) requires `get-state=="device"`,
  `get-serialno==PHONE_PINNED_SERIAL`, and
  `getprop ro.product.model=="CPH1938"` (`:164`).
- every ADB argv is `-s <pinned serial>` with `shell=False`, stdin disabled, and
  timeouts that kill the child (`:191-192`, `:205-243`).

`CONSTRAINT`: device switching, display `0`, and physical-display fallback are
not present and must not be added.

### 3.4 Observation consumption and verification

`IMPLEMENTED` — `PhoneTaskExecutor._observe()` (`phone_autonomy.py:542-574`):

- invokes `phone.state`, `phone.ui_tree`, and `phone.screenshot` through a
  `ScopedTools` allowlist equal to `OBSERVATION_TOOLS + {"phone.devices"} +
  AUTONOMOUS_ACTIONS` with a `MEDIUM_RISK` ceiling (`:36-41`, `:299-305`).
- derives `ui_hash = _hash_value(windows)` (`:559`),
  `screen_hash = _hash_file(path)` (`:565`), and
  `sensitive_category = _sensitive_ui(tree)` (`:560`).
- `_assert_observable()` fails closed on error or missing hashes (`:580-584`).
- `_verified_change()` requires all four hashes present and any inequality
  (`:626-630`). ADB exit status `0` alone is never treated as proof.
- `_Observation` stores only `display_id, ui_hash, screen_hash,
  sensitive_category, error_category` (`:251-258`) — **no timestamp, no
  observation ID, no dimensions**.

`RISK`: `_observe()` reads `hidden_display` from state and `display_id` from the
UI tree (`:545-559`) but ignores `shot.output["display_id"]` (`:562-565`); it
never asserts that all three agree. Because `screenshot()` and `ui_tree()` each
call `require_display()` independently (`:352`, `:379`), a display
reconfiguration between calls could mix observations. Full-PNG hashing can also
change on incidental animation or clock movement, yielding a false "verified"
transition.

### 3.5 External CUA grounding (contrast only)

`src/alan/tools/cua.py` performs desktop UI grounding through the external
`C:\work\agent-vision-toolkit` (`cua.py:54-68`, `:289-312`, `:598-618`) with
dedicated `[vision]` settings (`:257-266`). It is a **separate subsystem**: no
call path connects it to `VisionEngine` or to phone screenshots.

`RISK`: desktop bounding boxes from CUA must not be assumed valid for the
Android hidden display. Reusing CUA for phone grounding would be a second
grounding implementation and is out of scope.

## 4. Reusable interfaces for grounding

| Interface | Source | How it can be reused without duplication |
| --- | --- | --- |
| `PhoneTransport.screenshot()` | `phone_transport.py:351-376` | Sole image source; already pinned and hidden-display-only. |
| `PhoneTransport.ui_tree()` | `phone_transport.py:378-413` | Sole deterministic structural source; window titles/attrs only. |
| `Frame` | `camera/manager.py:46-57` | Existing bytes/size/timestamp contract for a vision adapter. |
| `VisionEngine.analyze_frame()` | `vision/engine.py:180-186` | Existing external-frame analysis seam. |
| `OBSERVATION_TOOLS` + `ScopedTools` | `phone_autonomy.py:36-41`, `:299-305` | Existing allowlist pattern for any new observation tool. |
| `_hash_value` / `_hash_file` | `phone_autonomy.py:804-818` | Existing SHA-256 fingerprinting for before/after verification. |
| `_sensitive_ui` / `sensitive_package` | `phone_autonomy.py:729-753` | Existing fail-closed screen/package denial. |
| `ToolSpec` / `ToolProvider` | `src/alan/interfaces/tools.py` | Existing registration pattern; risk and schema declared here. |
| `PhoneSafeEventBus` | `phone.py:45-89` | Existing masking for any new observation result. |

## 5. Proposed grounding design

Everything in this section is `PROPOSED`. No part of it exists in Phase 3A.

### 5.1 Two-channel model

Grounding should combine two channels, with the deterministic channel preferred:

1. **Structural channel (`PROPOSED`)** — extend observation to expose
   accessibility-level elements (text, `resource-id`, class, bounds, and
   clickable/focusable/enabled flags) rather than only window titles. The current
   `ui_tree()` window list is the starting point, not the endpoint.
2. **Vision channel (`PROPOSED`)** — use `VisionEngine.analyze_frame` on the
   screenshot only to disambiguate or locate elements the structural channel
   cannot identify. Vision output must be validated, never trusted for
   coordinates without bounds checking.

The vision channel must not become a second source of truth that bypasses the
structural channel and the gate.

### 5.2 Proposed element contract (`PROPOSED`)

A minimal, value-free-grounding record should carry:

- `display_id` (must match the observation's display)
- `captured_at` (ISO-8601 UTC)
- `source` (`"ui_tree"` or `"vision"`)
- `text` / `content_description` (redacted before logging)
- `resource_id`, `class_name`
- `bounds` as `{left, top, right, bottom}` in **display pixels**
- `center` derived from bounds
- `clickable`, `focusable`, `enabled`
- `confidence` (only meaningful for vision-sourced candidates)
- `candidate_count` and an `ambiguous` flag

No raw model response or raw screenshot should be persisted.

### 5.3 Candidate resolution (`PROPOSED`)

1. Resolve the requested target against structural elements first (exact then
   normalized text/`resource-id` match).
2. If zero structural matches, invoke the vision channel with a bounded prompt
   and a strict response validator.
3. Accept a vision candidate only when: bounds are within the observed display
   dimensions, confidence meets a configured threshold, and exactly one
   unambiguous candidate remains.
4. On zero matches, multiple ambiguous matches, missing dimensions, or display
   mismatch, return `BLOCKED` with a fixed reason — never guess a coordinate.

`RISK`: without step 3, a hallucinated box can become a real `phone.tap` on the
hidden display.

### 5.4 Coordinate validation (`PROPOSED`)

- Observation must return the hidden display's width/height. Today it does not
  (`phone_transport.py:371-413`).
- Coordinates are raw Android `input` integers; `tap`/`swipe` bound each value
  to `0..10000` (`phone_transport.py:422-435`, `_as_int` `:125-132`), and
  `phone.py:338-342` revalidates. This range is **not** the same as the real
  display resolution.
- Grounding must validate candidate centers against actual display dimensions
  before emitting `phone.tap`/`phone.swipe` arguments, and must convert or clamp
  only through an explicit, tested mapping.

### 5.5 Observation correlation (`PROPOSED`)

- Return `captured_at` and `display_id` from `screenshot()`, and add a shared
  correlation token to state/UI-tree/screenshot results.
- In `_observe()`, assert that state `hidden_display`, UI-tree `display_id`, and
  screenshot `display_id` are all equal and positive before grounding; otherwise
  fail closed (`:545-567` today does not do this).
- Use a bounded set of screenshot files with cleanup, since the current default
  path writes a unique file per observation with no cleanup found
  (`phone_transport.py:365-370`).

## 6. Recommended data flow

`PROPOSED` end-to-end flow for later phases:

```text
explicit phone.task plan (hand-authored)
  -> ToolRegistry -> PermissionGate/rules/guards -> ScopedTools
  -> PhoneTaskExecutor.run()
     -> begin() [pause/kill/budget checks]
     -> observe: phone.state + phone.ui_tree + phone.screenshot
        [assert display IDs agree; record timestamp + dimensions]
     -> sensitive-screen check [fail closed]
     -> resolve target:
          structural elements first
          else vision adapter: PNG -> JPEG Frame -> VisionEngine.analyze_frame
             -> strict validator (bounds/confidence/ambiguity)
     -> coordinate validation against display dimensions
     -> emit existing phone.tap / phone.swipe args via ScopedTools
     -> ToolRegistry -> PermissionGate -> ordinary phone tool -> pinned ADB
     -> re-observe -> hash-change verification -> audited result
```

The current implementation already covers the outer shell of this flow
(`phone.task` dispatch, observations, verification, gate path). The proposed
additions are the structural element extraction, the vision adapter/validator,
correlation metadata, and coordinate validation.

## 7. Security and reliability risks

| Risk | Evidence | Impact |
| --- | --- | --- |
| Window list mistaken for UI tree | `ui_tree()` returns only title/display/attrs (`phone_transport.py:378-413`). | A "grounding" feature could claim element understanding it does not have. |
| No display dimensions | `screenshot()`/`ui_tree()` return no width/height (`:371-413`). | Coordinates cannot be validated against the real screen. |
| Unenforced display correlation | `_observe()` ignores screenshot display ID (`phone_autonomy.py:562-565`). | Mixed-display observations could drive an action. |
| Timestamp only in filename | `phone_transport.py:366`; `_Observation` has no timestamp (`:251-258`). | Stale screenshot could be described as current. |
| Hash false positive | Full-PNG hashing (`phone_autonomy.py:565`, `:812-818`). | Animation/clock change can be read as a successful action. |
| Truncation blindness | `windows[:50]`, `attrs[:300]` (`phone_transport.py:404`, `:411`). | Relevant elements can be invisible to checks. |
| Hallucinated coordinates | Vision output is free text today (`vision/engine.py:40-57`). | A model could invent a button position. |
| CUA cross-contamination | Desktop grounding is a separate toolkit (`tools/cua.py:54-68`). | Desktop boxes are invalid on the Android display. |
| Remote screenshot egress | `VisionEngine` routes with `local_only=False` (`vision/engine.py:318-323`). | Screenships may leave the machine unless local routing is chosen. |
| Screenshot file growth | Unique file per observation, no cleanup found (`phone_transport.py:365-370`). | Unbounded disk use during a task. |

## 8. Required tests (proposed, not run)

1. `ui_tree()` parsing of title/display/attrs and hidden-display filtering
   (already covered in `tests/tools/test_phone_transport.py:186-207`); extend for
   any new element fields.
2. Screenshot PNG signature validation and invalid-image error category
   (already covered in `tests/tools/test_phone_transport.py:158-184`).
3. Display mismatch between state, UI tree, and screenshot produces `BLOCKED`.
4. Missing or zero display dimensions produce `BLOCKED`.
5. Candidate bounds outside display dimensions are rejected.
6. Zero matches, multiple ambiguous matches, and low confidence produce
   `BLOCKED`.
7. Sensitive UI/package still fails closed before any grounded action
   (already covered in `tests/tools/test_phone_autonomy.py:309-332`).
8. Grounded tap/swipe still flow through `ScopedTools` -> `ToolRegistry` ->
   gate and still require before/after hash verification
   (existing verification tests at `tests/tools/test_phone_autonomy.py:222-256`).
9. `phone.locate` remains absent; `phone.text`, `phone.home`, `phone.key(HOME)`
   remain blocked in autonomous tasks
   (`tests/tools/test_phone.py:110-112`, `tests/tools/test_phone_autonomy.py:334-349`).
10. Pause/kill during grounding prevents a subsequent action; resume is explicit
    (`tests/tools/test_phone_autonomy.py:260-307`).
11. Logs and events contain no raw goal, typed text, message content, raw model
    response, or sensitive matched text
    (`tests/tools/test_phone.py:180-187`, `tests/tools/test_phone_autonomy.py:495-521`).
12. No device-switch, display-`0`, or physical-display fallback argument is
    accepted (`phone.py:285-292`).

## 9. Constraints that must remain

These are `CONSTRAINT` items sourced from the existing code and tests. None may
be relaxed as part of Phase 3B-3D without a separate, validated decision.

- `phone.text` remains unavailable to autonomous tasks
  (`phone_autonomy.py:33-38`; test `test_phone_autonomy.py:334-349`).
- HOME / `KEYCODE_HOME` remains unavailable; autonomy allows only `BACK` for
  `phone.key` (`phone_autonomy.py:618-619`).
- `phone.locate` remains deferred and absent from the tool surface
  (`phone.py:141-213`; `test_phone.py:110-112`).
- No messaging, posting, purchases, financial, account, or external-communication
  actions from the phone action path; autonomous scope is only `tap`, `swipe`,
  `open_app`, `back`, `key` (`phone_autonomy.py:36-38`).
- Sensitive screens and packages fail closed
  (`phone_autonomy.py:73-98`, `:729-744`).
- No permission elevation; `FORBIDDEN` stays `shell.run_privileged` and
  `permissions.elevate` (`permissions/gate.py:32-34`).
- No physical-display fallback; display `0` is discarded and the virtual display
  is required (`phone_transport.py:297-329`, `config.py:369`).
- No device switching; serial is pinned and config overrides are discarded
  (`config.py:382-385`, `:958-961`, `phone_transport.py:176-177`).
- No autonomous installs or settings changes
  (`phone_autonomy.py:73-89`, `:618-623`).
- `phone.task` remains reachable only from explicit hand-authored plans; no
  natural-language planner rule emits it (`core/orchestrator.py:119-121`,
  `core/planner.py:120-122`).

## 10. Phase 3B-3D order

| Phase | Focus | Posture |
| --- | --- | --- |
| **3B — Observation bridge** | Add correlation metadata (timestamp, display ID, dimensions), extend observation to structural elements, and add the PNG→JPEG `Frame` adapter with strict result validation. Vision used for read-only description only. | Observation-only. No new action, no new engine/router/transport. |
| **3C — Grounding** | Implement two-channel candidate resolution and coordinate validation. Vision disambiguates; structural channel is preferred. `BLOCKED` on ambiguity or missing metadata. | Still no new action execution; produce grounding candidates only. |
| **3D — Bounded action integration** | Feed resolved candidates into the existing `phone.tap`/`phone.swipe` arguments through `ScopedTools` -> `ToolRegistry` -> gate, with existing verification and pause/kill/resume. | No expansion of blocked capabilities. No `text`/HOME/locate. |

## 11. Conclusion

`IMPLEMENTED`: hidden-display PNG screenshots, a window-level UI listing,
pinned/fail-closed transport, observation hashes, verification, redaction, and a
bounded autonomous executor.

`MISSING`: accessibility-level elements, display dimensions, observation
correlation, vision ingestion/validation, coordinate validation, and any
grounding implementation.

`PROPOSED`: a two-channel grounding design that prefers structural elements,
uses the existing `VisionEngine.analyze_frame` only to disambiguate, validates
every candidate against display bounds, and feeds only existing allowed actions
through the unchanged gate and verification path. No source changes were made in
Phase 3A.
