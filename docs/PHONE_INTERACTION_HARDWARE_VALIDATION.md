# Phone Interaction Tools — Hardware Validation Report

**Project:** Alan (`C:\work\Alan`)  
**Phase:** 1.5 — hardware validation only (no redesign, rebuild, or new implementation)  
**Date:** 2026-11-21  
**Device:** OPPO CPH1938, Android 11, ADB serial `QCAENF75C65P8SPB`  
**Overall status:** **BLOCKED** — 5 interaction tests passed on real hardware, 0 failures observed, 2 paths remain unverified/blocked (`phone.text`, HOME scoping / `phone.home`).  
**Artifacts:** `C:\Users\joshi\AppData\Local\Temp\opencode\phone15\` (screenshots, harness scripts, moved phone log).  
**Code changes:** none. No commit created.

---

## 1. Executive Summary

Validation was performed against the real OPPO A9 using the **actual registered `PhoneTools` provider executors** and the **real `PhoneTransport`**. Every interaction was sent with the pinned serial and a dynamically discovered hidden display ID (`6`). No physical-display fallback was used.

| Area | Status | Evidence |
|---|---|---|
| Preconditions | PASS | Gate verified device/model, one active scrcpy display, PhoneBox `:8765`, Iriun, 1080×2340 screenshot |
| `phone.tap` | PASS | YouTube search control opened; screenshot hash changed; hidden window isolated |
| `phone.swipe` | PASS | Hidden-display UI changed; screenshot hash changed; display 6 consistent |
| `phone.text` | BLOCKED | Command returned OK, but no verifiable text insertion in any safe disposable field |
| `phone.key` — BACK | PASS | Back exited calculator; screenshot + UI tree changed |
| `phone.key` — HOME | NOT TESTED | Virtual-display-only scoping not proven; not executed |
| `phone.open_app` | PASS | YouTube and calculator launched on display 6 only |
| `phone.back` | PASS | Calculator removed from hidden-display window tree |
| `phone.home` | NOT TESTED | Same HOME safety limitation; not executed |
| Rate limit (30/min) | PASS | Mocked: 30 attempts admitted, 31st `rate_limited`; failed attempts counted |
| Simulated disconnection | PASS | Mocked `PhoneError(category='transport_error')` surfaced correctly |
| Focused suite | PASS | `39 passed in 0.70s` |
| Teardown | PASS | Gate closed, scrcpy stopped, 0 scrcpy displays, PhoneBox + Iriun still up |

**No genuine PhoneTools code defect requiring a fix was identified.** The two blocked items are environmental/safety limitations, not proven implementation failures.

---

## 2. Objective and Scope

Objective: validate the seven implemented phone interaction tools against the actual device:

- A `phone.tap`
- B `phone.swipe`
- C `phone.text`
- D `phone.key`
- E `phone.open_app`
- F `phone.back`
- G `phone.home`

Scope boundaries observed:

- Hardware validation only; Phase 1 implementation was preserved.
- No rebuild, no architecture change, no invented tool signatures.
- No physical screen interaction and no writing to display `0`.
- No messaging, posting, liking/following, purchases, settings changes, account changes, installs, deletions, or security changes.
- PhoneBox and Iriun were kept operational throughout.
- Gate script `scripts/phone-gate.ps1` was not modified.

---

## 3. Device, Tooling, and Pinning Evidence

| Item | Value | Status |
|---|---|---|
| ADB | `C:\Users\joshi\tools\android-sdk\platform-tools\adb.exe` | PASS |
| scrcpy | `C:\Users\joshi\tools\scrcpy\scrcpy.exe` (resolved extraction path used by gate) | PASS |
| Serial | `QCAENF75C65P8SPB` | PASS |
| Model | `CPH1938` | PASS |
| Authorized | `true`, state `device` | PASS |
| `PhoneSettings.serial` | pinned in `src/alan/config.py`; configured serial read/discarded | PASS |
| Transport argv | `[adb, -s, QCAENF75C65P8SPB, ...]` | PASS |

`phone.devices` and `phone.state` both reported exactly one device and the dynamic hidden display `6`. The last run used display `6`, not the previously observed `5`, confirming IDs must be discovered each session.

---

## 4. Pre-Test Repository and Process State

`git status --porcelain=v1` was captured before testing. The repository already contained a large set of pre-existing modified/untracked files (Phase 1 work plus unrelated work). None were overwritten or reverted.

During validation the provider logging created one new untracked artifact:

- `C:\work\Alan\logs\phone-tools.log` (11,167 bytes, 61 JSONL records)

It was preserved at:

- `C:\Users\joshi\AppData\Local\Temp\opencode\phone15\phone-tools.log`

and removed from the repo afterward. The log contains no `ALAN_PHONE_TEST_123` occurrence (verified by exact string search), consistent with the redaction design.

**No tracked repository file was modified by Phase 1.5.**

---

## 5. Gate / Precondition Verification and Display Discovery

Commands used:

- `powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status`
- `powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action open`

Status before open:

```text
device=device model=CPH1938 serial=QCAENF75C65P8SPB
hidden-display= scrcpy-process=False
phonebox-agent(8765)=True iriun=True
stay-on-while-charging=7
```

Open result:

```text
device verified: serial=QCAENF75C65P8SPB model=CPH1938
PhoneBox agent already listening on 127.0.0.1:8765
Iriun Webcam already running
scrcpy started pid=22808
GATE OPEN: device=QCAENF75C65P8SPB hidden-room=display6 scrcpy_pid=22808
```

`dumpsys display` showed exactly one active `DisplayInfo{"scrcpy"...}` entry:

- `displayId 6`
- `type VIRTUAL`
- `uniqueId "virtual:com.android.shell,2000,scrcpy,0"`
- `real 1080 x 2340`

A stale `displayId=5` InputWindow entry appeared in `dumpsys input` for the same YouTube window, but **no active scrcpy DisplayInfo existed for display 5**. I paused testing, re-checked `dumpsys display`, gate status, and the running scrcpy process, then continued because the active display set contained only display `6`. No input was ever intentionally sent to display `5` or `0`.

**Precondition status: PASS.**

---

## 6. Initial Baseline Capture

| Item | Value |
|---|---|
| Serial | `QCAENF75C65P8SPB` |
| Dynamic display ID | `6` |
| Screenshot dimensions | `1080 x 2340` |
| Screenshot artifact | `00_initial.png`, 15,197 bytes, SHA-256 prefix `ca2e7ef708be4e08` |
| Initial image content | 1 unique color (blank hidden display before app launch) |
| Physical display | 15 windows observed; unchanged pattern throughout |
| PhoneBox `:8765` | listening |
| Iriun (PC) | running |
| Iriun (phone process) | observed in `ps -A` |
| `uiautomator dump` | unavailable (`could not get idle state`) |

The blank initial display confirms the screenshot path was reading the hidden room, not the populated physical screen. Grounding for taps was therefore taken from `dumpsys activity top` view bounds.

**Baseline status: PASS.**

---

## 7. TEST A — `phone.tap`

**Status: PASS**

- Setup: `phone.open_app("com.google.android.youtube")` launched YouTube on display `6` (screenshot `01_youtube_open.png`, 1,864,167 bytes, hash prefix `00d152cd44fa4bec`).
- Hidden-display window tree contained one YouTube window: `Shell$HomeActivity`.
- Intended action: `phone.tap(x=864, y=72)` — YouTube top-bar menu item at bounds `792,0-1080,144`.
- Before: `A_before.png`, hash prefix `00d152cd44fa4bec`.
- After: `A_after.png`, hash prefix `0937fa147176111c` (changed).
- View hierarchy after tap contained `app:id/menu_search` / `SearchAutoComplete`, proving the search UI opened.
- Hidden display remained `6`; physical display window list unchanged; PhoneBox and Iriun remained up.

No physical-screen takeover observed.

---

## 8. TEST B — `phone.swipe`

**Status: PASS**

- Intended action: `phone.swipe(x1=900,y1=520,x2=900,y2=1180,duration_ms=400)` on the hidden YouTube UI.
- Result: `{"ok": true, "display_id": 6}`.
- Before: `B_before.png`, hash prefix `0937fa147176111c`.
- After: `B_after.png`, hash prefix `6ea414c8959cdd74` (changed).
- `phone.ui_tree` still showed the single YouTube window on display `6`.
- Physical display window count remained 15; hidden display count remained 1.
- PhoneBox `:8765` true; Iriun true.

The screenshot change plus stable display/window isolation is the basis for PASS; exit code alone was not used.

---

## 9. TEST C — `phone.text`

**Status: BLOCKED**

Input attempted: `ALAN_PHONE_TEST_123` (valid per `validate_text`; spaces-to-`%s` rule irrelevant).

Evidence:

1. First attempt used the focused YouTube search field. `phone.text` returned OK, but the field-region pixel diff between `C_before.png` and `C_after.png` was zero in the known search-box rectangle (`x 72–1008`, `y 21–129`). The visible diff was elsewhere (`x 36–157`, `y 168–263`), consistent with unrelated UI/animation, not typed text.
2. A controlled retry explicitly tapped the `SearchAutoComplete` bounds (`x=400,y=75`), then typed again. Results:
   - `C2_focused.png`, hash prefix `6ea414c8959cdd74`
   - `C2_after.png`, hash prefix `18d3c10efbf76293`
   - field-region diff after typing: `max_delta=0`, `pixels_gt_8=0`, `pixels_gt_24=0`
   - `dumpsys activity top` did not show the string in the view hierarchy.
3. A browser address/search field was also opened (`com.heytap.browser`) as a second disposable-field candidate. It presented a privacy statement dialog; after dismissing it with BACK, no usable text field with verifiable bounds was exposed in the hidden-display view hierarchy.
4. The field was discarded with one scoped `phone.key(name="ESCAPE")` / cancel-style action; no ENTER or submit key was sent.
5. No messaging app was used. No SMS was sent (post-test `content://sms/sent` query returned `No result found.`).

Conclusion: the command path executes and returns OK, but **real-hardware insertion could not be verified** on this device/hidden display through any safe disposable field. Per the validation rule, this is **BLOCKED**, not PASS. No code fix was applied because no code-level defect was proven.

---

## 10. TEST D — `phone.key`

**Status: PASS (BACK) / NOT TESTED (HOME)**

### BACK — PASS

- Direct `phone.key(name="BACK")` was first issued in the browser home state and was accepted (`ok=true`, display `6`) but produced no visible state change (`D_before.png` and `D_after.png` both hash prefix `8910ab342a32b0df`), because there was no dismissible overlay at that moment.
- A conclusive BACK test was then performed after opening the calculator:
  - `phone.back()` result: `{"ok": true, "display_id": 6}`
  - `F_before.png` hash prefix `26bbdeeb142bc362`
  - `F_after.png` hash prefix `0c272d577fa42ec6`
  - Calculator windows disappeared from the hidden-display UI tree (`F_calculator_gone=true`)
- This confirms BACK is delivered to the hidden display and changes state.

### HOME — NOT TESTED

`validate_key()` allowlists `HOME`, and `phone_transport.home()` would send:

```text
adb -s QCAENF75C65P8SPB shell input -d <display> keyevent KEYCODE_HOME
```

Android `KEYCODE_HOME` is a system key handled by `PhoneWindowManager`. No evidence was obtained that it is guaranteed to remain confined to a virtual display. Because the safety precondition (“safely scoped to the virtual display”) could not be proven, **HOME was deliberately not executed**.

---

## 11. TEST E — `phone.open_app`

**Status: PASS**

- Intended action: `phone.open_app(package="com.coloros.calculator")`.
- Result: `{"ok": true, "package": "com.coloros.calculator", "display_id": 6}`.
- Before: `E_before.png`, hash prefix `8910ab342a32b0df`.
- After: `E_after.png`, hash prefix `6c2b2998ad9e084b` (changed).
- Hidden-display UI tree after launch contained:
  - `com.coloros.calculator/com.android.calculator2.Calculator`
- Physical display list unaffected; PhoneBox/Iriun remained up.
- Earlier in the run, YouTube was also launched successfully via the same tool on display `6`.

Both launches used validated package names and the strict single-quoted component launch path.

---

## 12. TEST F — `phone.back`

**Status: PASS**

- Result: `{"ok": true, "display_id": 6}`.
- Before: `F_before.png`, hash prefix `26bbdeeb142bc362`, calculator visible.
- After: `F_after.png`, hash prefix `0c272d577fa42ec6`, calculator gone.
- Hidden window count went `5 → 3`; remaining windows were browser + YouTube only.
- `F_calculator_gone=true`; `F_screenshot_changed=true`.
- No effect on physical display windows; PhoneBox `:8765` true; Iriun true.

This is distinct from the direct `phone.key(BACK)` control and confirms the dedicated `phone.back` wrapper.

---

## 13. TEST G — `phone.home`

**Status: NOT TESTED**

Not executed for the same reason as the HOME alias in TEST D: virtual-display-only scoping of `KEYCODE_HOME` was not proven. Executing it risked disturbing PhoneBox/Iriun on the physical display, which is explicitly forbidden.

Recommendation: before enabling this tool in autonomous flows, add a device-side probe or transport-level guard that proves HOME affects only the hidden display, or replace it with a virtual-display-safe launcher/navigation action. Until then, keep `phone.home` disabled in practice.

---

## 14. Rate-Limit Verification (Mocked / Controlled, Not Hardware)

**Status: PASS**

Verification used a fresh mocked `PhoneTools` instance with a fake transport; no device interaction.

- `provider._max_actions_per_minute = 30`
- 31 `phone.tap` attempts were issued.
- Attempts 1–30 were admitted; attempt 31 raised:
  - category: `rate_limited`
  - message: `phone action rate limit reached; wait a moment`
- Attempts 2 and 3 failed inside the handler with `command_failed` but still consumed budget.
- Final counts: 30 admitted, 28 handler successes, 2 handler failures counted.

This confirms failed actions are counted because `_check_rate_limit()` runs before handler execution.

---

## 15. Disconnection / Error Handling (Mocked Only)

**Status: PASS**

No USB cable was unplugged and no transport was destabilized. A fake transport raising:

```python
PhoneError("simulated adb disconnect", "transport_error")
```

from `screenshot()` produced:

```json
{
  "raised_phone_error": true,
  "category": "transport_error",
  "message": "simulated adb disconnect",
  "to_dict": {
    "error": "transport_error",
    "message": "simulated adb disconnect",
    "display_id": null
  },
  "physical_usb_action": false
}
```

The provider surfaced a structured, log-safe failure rather than an unhandled exception.

---

## 16. Isolation, Safety, and Post-Test Teardown

Teardown status: **PASS**

Final pre-close capture:

- `phone.state`: display `6`, authorized, model `CPH1938`
- `Z_final_before_close.png`: 248,724 bytes, hash prefix `0c272d577fa42ec6`
- Hidden windows: browser + YouTube only
- PhoneBox `:8765`: true
- Iriun: true
- One active scrcpy `DisplayInfo` (display `6`)

Gate close output:

```text
device verified: serial=QCAENF75C65P8SPB model=CPH1938
stopped scrcpy pid=22808
virtual-display(1) after close = False
```

Post-close verification:

- Gate status: `hidden-display=` (empty), `scrcpy-process=False`
- `dumpsys display` scrcpy DisplayInfo count: `0`
- No scrcpy process remains
- PhoneBox `:8765`: true
- Iriun: true
- Device remains authorized and reachable
- `content://sms/sent`: `No result found.`
- No posts, purchases, likes/follows, account edits, installs, settings changes, or data deletions were performed
- Only temporary UI state (hidden-display apps) was used; no phone reset
- No commit created
- New in-repo log artifact moved to temp evidence

Throughout testing, physical display window count stayed at 15 and no action was directed to display `0`. Any unexpected physical-screen takeover would have triggered an immediate stop; none occurred.

---

## 17. Findings, Status Matrix, Blockers, and Recommendations

### Status matrix

| Check | Final status |
|---|---|
| Preconditions / device pinning | PASS |
| Single active hidden display discovered dynamically | PASS |
| Initial hidden screenshot (1080×2340) | PASS |
| TEST A `phone.tap` | PASS |
| TEST B `phone.swipe` | PASS |
| TEST C `phone.text` | BLOCKED |
| TEST D `phone.key` BACK | PASS |
| TEST D `phone.key` HOME | NOT TESTED |
| TEST E `phone.open_app` | PASS |
| TEST F `phone.back` | PASS |
| TEST G `phone.home` | NOT TESTED |
| Rate limit 30/min (mocked) | PASS |
| Failed actions counted (mocked) | PASS |
| Simulated disconnection (mocked) | PASS |
| Focused test suite (39 tests) | PASS |
| PhoneBox operational before/after | PASS |
| Iriun operational before/after | PASS |
| Gate closure / display removal / scrcpy stopped | PASS |
| No messages/posts/purchases/account changes | PASS |
| Source changes or commit | NONE |

### Blockers

1. **`phone.text` unverified on hardware — BLOCKED.** The command succeeds at the transport layer, but no safe disposable field on this OPPO/Android 11 hidden display produced verifiable text insertion. Do not mark this tool hardware-validated yet.
2. **HOME scoping unproven — NOT TESTED.** `KEYCODE_HOME` may be system-global; executing it could disrupt PhoneBox/Iriun on the physical screen. `phone.home` and the HOME key alias should remain disabled until proven display-confined.

### Non-blocking observation

- `dumpsys input` showed a stale display `5` InputWindow referencing the same YouTube window while only display `6` existed as an active scrcpy display. This did not affect isolation, but future diagnostics should not infer hidden displays from `dumpsys input` alone; use `dumpsys display` / `phone.state`.

### Recommendations

- Keep ADB serial pinning, dynamic display discovery, fail-closed display checks, and the gate-only preparation flow unchanged.
- Add a dedicated virtual-display-safe HOME equivalent or a proof harness before enabling `phone.home`.
- For `phone.text`, add a deterministic on-device verification path (for example an accessibility dump that exposes field text, or an app with a confirmed editable field on the virtual display) before closing validation.
- Do not treat ADB exit code `0` as success for interaction tools; continue requiring screenshot/UI evidence.
