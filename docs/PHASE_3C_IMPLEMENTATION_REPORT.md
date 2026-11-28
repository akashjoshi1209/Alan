# Phase 3C — Implementation Report

Date: 2026-11-22
Project: `C:\work\Alan` (Alan)
Target context: OPPO A9 2020 / `CPH1938` / Android 11 / ADB serial `QCAENF75C65P8SPB`
Phase status: **implemented and mock-tested**. No physical device was touched. No
installs, settings changes, or commits were made. Phase 3D was not started.

## 1. What was implemented

Phase 3C adds bounded, **observation-only** UI grounding. It converts an
existing Phase 3B-correlated observation into evidence-backed UI candidates and
never executes an action.

### 1.1 Structural channel — `src/alan/tools/phone_transport.py`

New helpers and method:

- `_parse_bounds()` — parses Android `[left,top][right,bottom]` into a dict;
  `None` on malformed input.
- `_parse_ui_hierarchy()` — parses an `uiautomator dump` XML document into
  bounded elements carrying `element_id` (stable per capture, `el_NNN`), `text`,
  `content_description`, `resource_id`, `class_name`, `bounds`, `clickable`,
  `enabled`, `focused`, `scrollable`, `checkable`, `checked`, `password`.
  Password-field text and content description are blanked at extraction time.
  Rejects oversize documents (`>2,000,000` bytes), `>500` elements, invalid
  UTF-8, missing/wrong root, malformed XML and zero-element documents with the
  fixed categories `ui_hierarchy_too_large` / `ui_hierarchy_invalid`.
- `PhoneTransport.ui_hierarchy(correlation_id=None)` — invokes only fixed
  allowlisted argv (`shell uiautomator dump <fixed device path>`, then `shell cat
  <path>`), cleans the device file in `finally`, and returns
  `{kind, display_id, display_association, elements, count, captured_at,
  correlation_id}` with the caller's correlation ID and the discovered display.
  No tool argument reaches the command; command timeouts use the existing
  `command_timeout`; output is bounded by the parser limits above.

No LLM argument is forwarded to ADB; there is no shell, no serial argument, no
display `0` fallback and no device switching.

### 1.2 Grounding module — `src/alan/tools/phone_grounding.py` (new)

- **Fixed vocabulary** — statuses `VALIDATED`, `AMBIGUOUS`, `BLOCKED`,
  `INVALID`; rejection categories are a closed set (`stale_observation`,
  `cycle_reuse`, `missing_correlation_id`, `display_mismatch`,
  `missing_dimensions`, `malformed_hierarchy`, `invalid_bounds`,
  `out_of_bounds`, `no_match`, `ambiguous_match`, `conflicting_evidence`,
  `low_confidence`, `invalid_vision_response`, `sensitive_screen`,
  `invalid_target`).
- **`GroundedResult` / `GroundedCandidate`** — typed contracts. `bounds` and
  `center` exist **only** when `status == VALIDATED`; `__post_init__` raises on
  any violation, and `to_dict()` omits coordinate keys otherwise.
- **`GroundingFreshness`** — default max observation age `5` seconds, hard
  bounded to `1-10` seconds (out-of-range values clamp to the nearest bound).
  Separate from Phase 3B's observation window.
- **`ObservationBundle`** — input contract binding correlation ID, display ID,
  timezone-aware UTC timestamp, real PNG dimensions, hierarchy, screenshot PNG
  and optional window tree.
- **`GroundingResolver`** — validates freshness and safety first, consumes the
  correlation cycle once, then resolves the target:
  1. structural exact/normalized text, content-description or resource-ID match
     among clickable elements;
  2. one match → `VALIDATED` after coordinate validation;
  3. multiple matches → `AMBIGUOUS` (no coordinates) unless vision disambiguates
     to exactly one matching box;
  4. zero matches → vision supplement, else `BLOCKED`/`no_match`.
  Conflicting or multiply-ambiguous evidence yields `BLOCKED` with a fixed
  category, never a guessed coordinate.
- **`VisionGroundingAdapter`** — reuses `VisionEngine.analyze_frame` unchanged.
  Converts the correlated PNG to a JPEG `Frame`, sends a bounded JSON-only
  prompt, and treats the reply as untrusted: strict JSON shape check, ≤10
  candidates, integer bounds, closed confidence range, confidence threshold,
  and coordinate bounds validation. Model output may supply only `text`,
  `bounds` and `confidence`; `resource_id` and `class_name` are always emitted
  empty so a model cannot fabricate them.
- **Freshness gates** — naive/unparseable timestamps, bad correlation IDs,
  display mismatch, non-positive/missing dimensions, ages outside the policy
  and capture windows beyond the bound all fail closed before resolution.
- **Sensitive-screen protection** — mirrors the fail-closed executor vocabulary
  (banking/UPI/payments/wallets, finance, accounts/credentials/passwords/auth,
  messaging/social/email, Android settings/permission/install flows, device
  admin, developer options, factory reset). Only a fixed category is emitted;
  matched text is never logged.
- **Cycle discipline** — a correlation ID is consumed after it passes freshness
  and safety, so candidates cannot be reused across cycles.

### 1.3 Coordinate convention

Display pixels, origin at top-left, x right, y down. `bounds = (left, top,
right, bottom)` from Android `[l,t][r,b]`; `center = ((left+right)//2,
(top+bottom)//2)`. This is the same top-left pixel space used by `adb shell
input tap`. No scaling or clamping: negative values, zero-size boxes,
non-integer/malformed bounds, and boxes outside the correlated screenshot's
`width`/`height` are rejected.

### 1.4 Display-association caveat (documented, not fabricated)

`uiautomator dump` on Android 11 cannot target a specific display. The
accessibility result records the discovered hidden display ID for Phase 3B
correlation and sets `display_association = "unverified_by_command"`. The module
does not claim the dump itself proves which display produced it; the resolver
requires the hierarchy's `display_id` to equal the correlated screenshot's
display, and the report states this limitation rather than inventing
confirmation.

## 2. What was explicitly NOT changed

- No `phone.tap`, `phone.swipe`, `phone.text`, HOME/`KEYCODE_HOME`, or
  candidate-to-action execution. No new autonomous action tool.
- No change to `AUTONOMOUS_ACTIONS`, `OBSERVATION_TOOLS`, `PhoneTaskExecutor`
  action behavior, permission gate/rules/guards, or permission elevation.
- No change to `core/planner.py`, `core/orchestrator.py`, or `runtime.py` wiring.
- No second transport, vision engine, or model router. `VisionEngine`,
  `ModelRouter`, `ModelCategory.VISION` and `PhoneTransport` action methods are
  untouched (the transport gained one new read-only observation method only).
- No config/settings edits: the freshness policy lives in the grounding module.
- No physical-device test, install, settings change, or commit.
- Unrelated pre-existing uncommitted changes were left untouched.

The grounding library is intentionally not wired into the executor or tool
registry. Feeding a `VALIDATED` candidate into `phone.tap`/`phone.swipe` through
`ScopedTools` → `ToolRegistry` → gate, with before/after verification, is Phase
3D and was not started.

## 3. Verification

Focused suites were run with the project's pinned interpreter:

```text
& .venv\Scripts\python.exe -m pytest -q \
  tests/tools/test_phone_grounding.py \
  tests/tools/test_phone_transport.py \
  tests/tools/test_phone.py \
  tests/tools/test_phone_autonomy.py
```

Result: **108 passed in 1.53s** (final run of the exact command above).

Tests added in `tests/tools/test_phone_grounding.py` (mock-only) cover:

- hierarchy field/bounds parsing, password blanking, malformed/oversize/empty
  rejection, and fixed-command construction with correlation preservation;
- timezone-aware parsing, freshness policy clamping, stale/naive/mismatched
  correlation/display/missing-dimension/cycle-reuse blocking;
- coordinate validation (negative, zero-size, malformed, out-of-bounds) and the
  documented center convention;
- single structural match → `VALIDATED` with geometry, multiple → `AMBIGUOUS`
  without geometry, non-clickable ignored, invalid target, sensitive-screen
  blocking, and the invariant that non-`VALIDATED` results never expose
  coordinates;
- vision JSON validation, invalid JSON, out-of-bounds and low-confidence
  rejection, ignored fabricated resource ID/class, vision disambiguation and
  conflict rejection, and non-PNG input rejection.

No full-repository suite was run, so no whole-suite claim is made. Phase 3B's
80-pass focused run remains the evidence for the correlated-observation layer.

## 4. Files changed in this phase

- `src/alan/tools/phone_transport.py` — added structural extraction helpers and
  `ui_hierarchy()`.
- `src/alan/tools/phone_grounding.py` — new observation-only grounding module.
- `tests/tools/test_phone_grounding.py` — new mock-only test suite.
- `docs/PHASE_3C_IMPLEMENTATION_REPORT.md` — this report.

Stop here: Phase 3C is complete and Phase 3D was not started.
