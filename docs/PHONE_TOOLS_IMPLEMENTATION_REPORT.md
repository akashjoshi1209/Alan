# Phone Tools — Phase 1 Implementation Report

Date: 2026-11-21
Project: `C:\work\Alan` (Alan)
Target device: OPPO CPH1938, Android 11, ADB serial `QCAENF75C65P8SPB`

## 1. Scope

Phase 1 adds Python-side detection, observation and bounded interaction with the
already-authorized phone through Alan's existing tool architecture. It does **not**
change the orchestrator, planner, model router, model intelligence, vision engine,
camera manager, scheduler, memory, agents, chat/voice/desktop UIs, PhoneBox or Iriun.
`scripts/phone-gate.ps1` is unchanged and remains the only preparer of the hidden room.

## 2. Implemented

### New files

| File | Purpose |
| --- | --- |
| `src/alan/tools/phone_transport.py` | The only module in Alan that starts an ADB process. Pinned serial, allowlisted argv, no shell, dynamic virtual-display discovery, PNG capture, hidden-display input, structured errors, process cleanup. |
| `src/alan/tools/phone.py` | `PhoneTools` provider: 11 tool specs, risk levels + capabilities, rate limiting, redacted phone log, phone-specific events, safe text masking. |
| `tests/tools/test_phone_transport.py` | 21 mocked transport tests (command shape, safety, errors, lifecycle). |
| `tests/tools/test_phone.py` | 18 mocked provider/config/runtime tests. |

### Modified files

| File | Change |
| --- | --- |
| `src/alan/config.py` | Added `PHONE_PINNED_SERIAL`, `PhoneSettings`, `Settings.phone`, and optional `[phone]` table loading. Defaults: `enabled=False`, pinned serial, both timeouts positive, `virtual_display_required=True`, `logging_enabled=True`. |
| `src/alan/runtime.py` | Registers `PhoneTools` only when `[phone] enabled = true` and `register_tools=True`; no process starts at build time; transport is closed on `AlanRuntime.close()`; uses a narrow `PhoneSafeEventBus` only when phone is enabled. |

### Tool surface (exactly 11; `phone.locate` deferred)

| Observation (`SAFE`, `phone.observe`) | Action (`MEDIUM_RISK`, `phone.act`, timeout ≤ 30s) |
| --- | --- |
| `phone.devices` | `phone.tap` |
| `phone.state` | `phone.swipe` |
| `phone.screenshot` | `phone.text` |
| `phone.ui_tree` | `phone.key` |
| | `phone.open_app` |
| | `phone.home` |
| | `phone.back` |

### Safety invariants enforced in code

- Every ADB argv is `[adb, "-s", "QCAENF75C65P8SPB", ...]`; the serial cannot come from a tool argument, config, or LLM. A differing constructor serial raises `ValueError`.
- `PhoneSettings.__post_init__` rewrites any configured serial back to the pinned value; `[phone].serial` is read and discarded so old configs still load.
- No `shell=True`, no executable from tool args, no arbitrary command strings; timeouts, captured stdout/stderr, return-code checks, kill-on-timeout and tracked-process cleanup.
- Display ID is discovered from `dumpsys display` on every operation; ID `4` is never assumed, display `0` is never targeted, multiple scrcpy displays fail closed.
- Screenshots use `exec-out` (raw binary) and validate the full 8-byte PNG signature.
- Input uses `input -d <display>`; app launch uses `am start --display <display>`; no physical-screen fallback exists.
- Package names, key names, coordinates, duration and typed text are allowlisted/validated before any process starts; typed text never reaches the phone log.
- Actions are rate-limited to 30/minute. `MEDIUM_RISK` actions still require the normal permission gate and confirmation.
- Log: `C:\work\Alan\logs\phone-tools.log` (JSONL) records timestamp, tool, display ID, target package, duration, success and a fixed error category — never raw errors or typed text.

## 3. Mock-tested

- Focused suite: `39 passed` (`tests/tools/test_phone_transport.py`, `tests/tools/test_phone.py`).
- Broader regression suite: `379 passed, 141 subtests passed` (smoke, providers, core, rules, guards, general tool dispatch, desktop startup + the focused tests).
- Mock tests cover command construction, pinning, authorization/offline/wrong-model detection, timeout kill, dynamic display discovery (including ambiguous/missing displays), hidden-display-only screenshots/UI/windows/input, app resolution and quoted launch, invalid-argument rejection, permissions, confirmation, rate limiting, log fields, redaction, event emission, config overlay and runtime registration/cleanup.
- **These are mocks and do not by themselves prove any physical-device behavior.**

## 4. Physically tested

Gate was opened with `powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action open`, then the real `PhoneTransport` was exercised, then the gate was closed again (`-Action close`) to restore the original state.

Observed:

- `verify_device()` → serial `QCAENF75C65P8SPB`, model `CPH1938`, state `device`, authorized `true`.
- `discover_display()` → dynamic display **5**, name `scrcpy`. `dumpsys display` showed exactly one scrcpy display (no duplicate).
- `screenshot()` → valid PNG, **1080 × 2340**, 166,151 bytes, 12,049 unique colours (real UI content, not a blank frame), `display_id=5`.
- `open_app("com.google.android.youtube")` → resolved component `com.google.android.youtube/.app.honeycomb.Shell$HomeActivity`, launched with `--display 5`.
- `ui_tree()` → exactly one window on display 5: `Window{... com.google.android.youtube/...Shell$HomeActivity}`; no physical-display windows included.
- `back()` → succeeded on display 5; UI tree still showed only the hidden-display window.
- PhoneBox agent listening on 8765 and Iriun Webcam process running; `dumpsys window windows` showed both apps on physical display 0 and **no** phone tool input was sent to display 0.
- Final gate status returned to `hidden-display=` (blank), `scrcpy-process=False`, with PhoneBox and Iriun still running.

No installs, sign-ins, messages, settings changes, destructive operations or physical-screen input were performed.

### Two real-device defects found and fixed during physical verification

1. `adb shell screencap` corrupted the PNG stream through ADB's PTY newline
   translation (signature `89 50 4e 47 0d 0d 0a 1a 0d 0a`). Switched to
   `adb exec-out screencap` and full 8-byte signature validation; added a
   regression test.
2. Android 11 prepends a `priority=...` line to `cmd package resolve-activity`,
   and the device shell strips everything after `$` in inner-class component
   names, so YouTube never launched. Component resolution now scans all lines,
   validates strictly, and single-quotes the component; added regression tests.

## 5. Not tested

- `phone.text`, `phone.swipe`, `phone.tap` and `phone.key` against the physical hidden display (mock-tested only; harmless but unnecessary for this verification).
- Sustained rate-limit behavior over a real minute (unit-tested with a lowered threshold).
- Behavior during an ADB disconnect mid-action (error mapping is mock-tested only).
- `phone.locate` — intentionally deferred; no existing vision/grounding interface was modified for Phase 1.
- Visual semantic content of the screenshot was not inspected by a human or a vision model; only structural/image-integrity checks were made.

## 6. Blocked

None. The earlier websearch attempt for Android 11 multi-display documentation returned HTTP 402, but local ADB probes and the gate script provided the needed behavior; it did not block implementation or physical verification.

## 7. Enabling

Add to `config/settings.toml` (all keys optional; phone is off by default):

```toml
[phone]
enabled = true
# serial is pinned to QCAENF75C65P8SPB and cannot be changed here
command_timeout = 15.0
screenshot_timeout = 20.0
virtual_display_required = true
logging_enabled = true
```

Then open the bridge with `powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action open`. Alan itself does not open or close the gate.
