# Phase 3B — Observation Metadata & Correlation Implementation Report

**Date:** 2026-11-22
**Project:** `C:\work\Alan` (Alan)
**Target context only:** OPPO A9 2020 / `CPH1938` / Android 11 / ADB serial `QCAENF75C65P8SPB`
**Classification:** INFORMATIONAL
**Scope:** Observation-layer metadata and same-cycle correlation only. Strictly observation-only.

---

## 1. Status and summary

Phase 3B is **implemented and verified** against mock-only tests. One shared
correlation ID is minted per observation cycle and threaded through the three
existing observation tools (`phone.state`, `phone.ui_tree`, `phone.screenshot`).
Every observation now returns a timezone-aware UTC `captured_at`, a
`correlation_id`, and a positive `display_id`; the screenshot additionally
returns real pixel `width`/`height` parsed from the captured PNG header.

`PhoneTaskExecutor._observe()` now treats the three calls as one atomic
observation: it verifies display agreement, correlation agreement, timestamp
validity and freshness, real screenshot dimensions, and a bounded cycle window.
Any disagreement, missing/invalid field, unreliable association, or stale data
raises `PhoneTaskBlocked` with one of three fixed categories and returns the
canonical `BLOCKED` status. No partial or repaired observation is ever returned.

No physical-device action was performed. No install, settings change, reset,
revert, or commit was made. No files outside the implementation and test set
below were written by this phase.

---

## 2. What was implemented

### 2.1 Transport metadata — `src/alan/tools/phone_transport.py`

- Added `_PNG_SIGNATURE` and `_png_dimensions(raw)`. Dimensions are read from
  the captured PNG's IHDR chunk with `struct.unpack(">II", raw[16:24])`; never
  guessed, hardcoded, or taken from a device property. Non-PNG data, a missing
  IHDR, or nonpositive dimensions raise `PhoneCommandError(..., "screenshot_invalid")`.
- Added `_observation_stamp(correlation_id)` returning
  `(utcnow().isoformat(), correlation_id or new_id("obs_"))`. Timestamps are
  timezone-aware UTC; when a caller omits the ID the transport mints one so the
  public, direct-call behavior stays backward-compatible.
- `state(correlation_id=None)` now returns `display_id`, `captured_at`, and
  `correlation_id` in addition to its existing `hidden_display` field.
- `screenshot(path=None, correlation_id=None)` now returns `captured_at`,
  `correlation_id`, `width`, and `height` (from the real PNG) in addition to its
  existing `path`, `display_id`, `bytes`, and `format`.
- `ui_tree(correlation_id=None)` now returns `captured_at` and `correlation_id`
  in addition to its existing `kind`, `display_id`, `windows`, and `count`.
- Pinned serial, display discovery (`require_display()`), ADB/PTY handling, and
  all input actions are unchanged. There is no physical display `0` fallback.

### 2.2 Public observation tools — `src/alan/tools/phone.py`

- The three observation tool input schemas accept one optional `correlation_id`
  string (`minLength: 1`, `maxLength: 120`). This is additive; callers that pass
  no arguments behave exactly as before.
- The observation handlers (`_state`, `_screenshot`, `_ui_tree`) forward the
  optional `correlation_id` to the transport via keyword argument.
- The shared observation output schema now advertises `captured_at`,
  `correlation_id`, `width`, and `height`.
- No action tool, permission, gate, or risk level changed. `phone.text`,
  `phone.home`, HOME/`KEYCODE_HOME`, and `phone.locate` remain unavailable to
  autonomy.

### 2.3 Correlation and fail-closed validation — `src/alan/tools/phone_autonomy.py`

- Imported `datetime`/`timezone` and added `_parse_captured_at()`, which accepts
  only non-empty ISO-8601 strings that carry a timezone offset and normalizes
  them to UTC. Naive or malformed timestamps return `None` and fail closed.
- Extended `_Observation` with `correlation_id`, `captured_at`, `width`,
  `height`, and `window_ms`. These are populated only for a fully validated
  cycle.
- Added three fixed categories to `_ALLOWED_CATEGORIES` and `_CATEGORY_HINTS`:
  `observation_incomplete`, `observation_mismatch`, `observation_stale`.
- Rewrote `_observe()`:
  1. Mints one `obs_`-prefixed correlation ID and a monotonic cycle start time.
  2. Invokes all three observation tools with that same `correlation_id`.
  3. Requires all three invocations to succeed and return dictionaries; tool or
     transport errors are mapped through the existing fixed-category vocabulary.
  4. Requires a positive integer `display_id` in all three payloads (accepting
     the legacy `hidden_display` key only on `state`, never a `0`/physical
     fallback) and requires the three values to be identical.
  5. Requires all three payloads to echo the minted `correlation_id`.
  6. Requires all three `captured_at` values to parse as timezone-aware UTC;
     rejects a spread wider than the configured window, a capture older than the
     window, and a monotonic cycle that itself exceeds the window.
  7. Requires positive integer screenshot `width`/`height`.
  8. Builds the `_Observation` only after all checks pass, and rejects a cycle
     whose UI-tree or screenshot hash is empty.
  Every failure raises `PhoneTaskBlocked` with a fixed category, which the
  existing task loop maps to the canonical `BLOCKED` status. No silent repair.

### 2.4 Configuration — `src/alan/config.py`, `src/alan/runtime.py`

- Added bounded `PhoneSettings.observation_max_window_seconds: float = 60.0`
  (clamped to `[5.0, 300.0]` in `__post_init__` and in the config overlay) and
  exposed it in the phone runtime status diagnostics.
- `autonomy_enabled` remains `False` by default; nothing in this phase enables it.

---

## 3. Observation data contract

| Observation | Required metadata added this phase | Source of truth |
| --- | --- | --- |
| `phone.state` | `display_id`, `captured_at`, `correlation_id` | `require_display()`-derived ID; `utcnow()`; caller ID |
| `phone.ui_tree` | `display_id`, `captured_at`, `correlation_id` | `require_display()`-derived ID; `utcnow()`; caller ID |
| `phone.screenshot` | `display_id`, `captured_at`, `correlation_id`, `width`, `height` | `require_display()`-derived ID; `utcnow()`; caller ID; PNG IHDR |

- One shared correlation ID per `_observe()` cycle; all three must echo it.
- `display_id` must be a positive integer and equal across all three.
- `captured_at` must be timezone-aware ISO-8601 UTC (offset-bearing).
- `width`/`height` come only from the captured PNG's IHDR header.
- There is no device switching, no hardcoded display, and no hardcoded dimensions.

---

## 4. Fail-closed behavior

| Condition | Result |
| --- | --- |
| Any observation tool call fails / transport error | `BLOCKED` with the mapped fixed category |
| Missing or non-dict observation output | `BLOCKED / observation_incomplete` |
| Missing/invalid (≤ 0, bool, non-int) display ID in any observation | `BLOCKED / observation_incomplete` |
| Display IDs disagree across the three observations | `BLOCKED / observation_mismatch` |
| Any observation's `correlation_id` differs from the minted ID | `BLOCKED / observation_mismatch` |
| Missing/naive/malformed `captured_at` | `BLOCKED / observation_incomplete` |
| Timestamp spread or age beyond the window, or cycle over the window | `BLOCKED / observation_stale` |
| Missing/zero/invalid screenshot `width` or `height` | `BLOCKED / observation_incomplete` |
| Empty UI-tree or screenshot hash | `BLOCKED / observation_incomplete` |

The observation is returned to the action/verification path only when every
check passes. No repair, no physical display `0`, no device fallback.

---

## 5. Tests added (mock-only)

- `tests/tools/test_phone_transport.py`
  - Valid minimal PNG with a real IHDR fixture (720x1280).
  - Screenshot returns real IHDR dimensions, UTC timestamp, and echoed correlation ID.
  - Screenshot mints an `obs_` correlation ID when none is supplied.
  - Non-PNG and PNG-without-IHDR fail closed with `screenshot_invalid`.
  - State and UI-tree return metadata for one observation cycle.
- `tests/tools/test_phone.py`
  - Direct public calls without a correlation ID remain backward-compatible.
  - Optional `correlation_id` is forwarded by all three observation tools.
- `tests/tools/test_phone_autonomy.py`
  - Valid, fully matching observation is accepted and the task verifies.
  - Mismatched display IDs, physical display `0`, mismatched correlation IDs,
    missing display metadata, missing/zero screenshot dimensions, missing/naive
    timestamps, stale observations, and over-window captures all fail closed.
  - A dynamically discovered, non-hardcoded virtual display ID (27) is accepted.
  - Existing verification and config-overlay tests were updated to emit and
    assert the new metadata and the clamped observation window.

All tests use fakes/mocks; none touches a physical device.

---

## 6. Test evidence

Environment: `C:\work\Alan`, Python from `.venv\Scripts\python.exe`, pytest with
the repository's `pytest.ini` and root `conftest.py` (which puts `src` on the
path). Canonical command used:

```
.venv\Scripts\python.exe -m pytest -q tests/tools/test_phone_transport.py tests/tools/test_phone.py tests/tools/test_phone_autonomy.py
```

Result:

```
........................................................................ [ 90%]
........                                                                 [100%]
80 passed in 1.52s
```

Per-suite runs (same interpreter, same flags):

```
.venv\Scripts\python.exe -m pytest -q tests/tools/test_phone_transport.py
24 passed in 0.53s

.venv\Scripts\python.exe -m pytest -q tests/tools/test_phone.py
20 passed in 0.61s

.venv\Scripts\python.exe -m pytest -q tests/tools/test_phone_autonomy.py
36 passed in 1.22s
```

**Counts:** 80 passed, 0 failed, 0 skipped (24 + 20 + 36).
The full repository suite was **not** run in this phase; no full-suite claim is made.

Note: `python -m unittest ...` from the repository root fails to import `alan`
because `src` is not on `sys.path` for that runner; the pytest invocation above
is the repository's working canonical runner and was used for all evidence.

---

## 7. Constraints preserved / non-goals

The following were explicitly **not** added or changed in Phase 3B:

- No new VisionEngine, model router, or model-routing change.
- No image interpretation, OCR, accessibility extraction, or bounding boxes.
- No new phone action tool; no `phone.locate`; no `phone.text` for autonomy; no
  HOME/`KEYCODE_HOME` enablement.
- No planner, orchestrator, permission, or action-verification logic change.
- No change to `scripts/phone-gate.ps1` or any gate behavior.
- No `autonomy_enabled` enablement (default remains `False`).
- No physical-device action, install, or settings change.
- No reset, revert, overwrite of unrelated work, or commit.

Unrelated pre-existing uncommitted changes in the working tree were left
untouched.

---

## 8. Files changed by this phase

Modified for implementation:

- `src/alan/tools/phone_transport.py`
- `src/alan/tools/phone.py`
- `src/alan/tools/phone_autonomy.py`
- `src/alan/config.py`
- `src/alan/runtime.py`

Modified for tests:

- `tests/tools/test_phone_transport.py`
- `tests/tools/test_phone.py`
- `tests/tools/test_phone_autonomy.py`

Created for documentation:

- `docs/PHASE_3B_IMPLEMENTATION_REPORT.md` (this file)

---

## 9. Deferred (not part of Phase 3B)

Per the Phase 3A integration plan, the PNG-to-`Frame` adapter, vision
description path, grounding validator, candidate resolution, and bounded action
integration belong to later phases. This phase deliberately stops at trusted,
correlated observation metadata. Phase 3C was **not** started.
