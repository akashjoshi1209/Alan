# Phase A — Hidden Virtual Display Root-Cause Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
HEAD: `4d9732598e4bcbe264067a0dd5a0d4321752c562`  
Authorized device: OPPO A9 2020 / `CPH1938` / Android 11 / ADB serial `QCAENF75C65P8SPB`

## Status

**BLOCKED** — root cause identified; remediation is outside the authorized scope.

This phase did not change source, configuration, the protected gate, PhoneBox,
Iriun, or the device. Only pinned read-only ADB commands and the authorized
`phone-gate.ps1 -Action status` were executed.

## Question

Why is there no positive hidden virtual display for Phase 3D-E/3D-F, even though
`scrcpy.out.log` historically recorded a successful virtual display?

## Evidence

### Device identity (all commands pinned with `-s QCAENF75C65P8SPB`)

```text
adb get-state              = device
adb get-serialno           = QCAENF75C65P8SPB
adb shell getprop ro.product.model = CPH1938
adb shell getprop ro.build.version.release = 11
```

### Authorized gate status

```text
2026-11-23 09:14:20 [STATUS] device=device model=CPH1938 serial=QCAENF75C65P8SPB
2026-11-23 09:14:20 [STATUS] hidden-display= scrcpy-process=False
2026-11-23 09:14:20 [STATUS] phonebox-agent(8765)=True iriun=True
2026-11-23 09:14:20 [STATUS] stay-on-while-charging=7 (7 = AC+USB+wireless)
```

A process enumeration found Iriun, the pre-existing ADB server, and PhoneBox,
but **no `scrcpy.exe` process**.

### Live display dump

`adb -s QCAENF75C65P8SPB shell dumpsys display` was captured outside the
repository. The authoritative observations were:

```text
DisplayDeviceInfo entries = 1
DisplayDeviceInfo{"Built-in Screen": ...}
mDisplayId=0
mNextNonDefaultDisplayId=8
scrcpy DisplayInfo regex match = False
all DisplayInfo displayId values = 0
```

`mNextNonDefaultDisplayId=8` is consistent with the historical virtual display
IDs 4, 5, 6, and 7 seen in the gate log: Android did not reuse a fixed ID. There
is currently no scrcpy display entry, so dynamic discovery correctly returns no
display.

### Gate log timeline

Relevant entries from `logs/phone-gate.log`:

| Time | Observation |
| --- | --- |
| 2026-11-21 19:35:08 | Early status output contained ADB help text; later status is correctly pinned. |
| 2026-11-21 19:35:44 | `scrcpy started pid=12656` with `--new-display`. |
| 2026-11-21 19:35:46 | `FAIL: virtual display (id 1) did not appear` (older gate message). |
| 2026-11-21 19:37:16 | `GATE OPEN ... hidden-room=display0` (older gate revision). |
| 2026-11-21 19:37:46 | Reused existing virtual `display4`; status showed `hidden-display=4`. |
| 2026-11-21 22:49:47 | Opened `display5`. |
| 2026-11-21 22:57:21 | Explicit `CLOSE` stopped `scrcpy pid=23644`; status then blank. |
| 2026-11-21 23:03:08 | Opened `display6`. |
| 2026-11-21 23:16:50 | Explicit `CLOSE` stopped `scrcpy pid=22808`; status then blank. |
| 2026-11-22 00:23:32 | Opened `display7`. |
| 2026-11-22 00:27:55 | Explicit `CLOSE` stopped `scrcpy pid=10708`; status then blank. |
| 2026-11-22 00:28:04 → 2026-11-23 09:14:20 | Every status reports `hidden-display=` and `scrcpy-process=False`. |

The last successful `scrcpy.out.log` records:

```text
INFO: ADB device found: ... QCAENF75C65P8SPB device CPH1938
[server] INFO: Device: [OPPO] OPPO CPH1938 (Android 11)
[server] INFO: New display: 1080x2340/480 (id=7)
```

`scrcpy.err.log` contains only the push confirmation and a non-fatal encoder
size warning. There is no crash/exit error indicating that scrcpy failed on its
own in the latest run.

## Root cause

The hidden display is absent because the gate is closed. The last recorded
successful hidden room (`display7`) was explicitly closed at
`2026-11-22 00:27:55`; no subsequent open is recorded, no scrcpy process is
running, and Android therefore removed the virtual display. Current live state
contains only physical display `0`.

This is **not** a `PhoneTransport` discovery defect and **not** a reason to
hardcode or reuse a display ID. `PhoneTransport._parse_display()` already
requires a live `DisplayInfo{"scrcpy", displayId N`, discards `0`, rejects
ambiguous matches, and fails closed when no display exists. The protected gate
also performs dynamic discovery from the same authoritative line.

Two historical anomalies were examined and do not change the conclusion:

1. The first open failure at `19:35:46` used the message `virtual display (id 1)`,
   which does not exist in the current gate script. It belongs to an older gate
   revision.
2. The `display0` result at `19:37:16` likewise precedes the current
   scrcpy-specific gate regex; the current script text and line numbers differ
   from those log messages. The current transport explicitly discards `0`, so a
   physical display cannot be promoted to the hidden room through Alan's
   runtime path.

`scripts/phone-gate.ps1` is untracked relative to HEAD and is explicitly a
protected preparer: the roadmap permits only `-Action status`. It was not
modified.

## Failure classification

`ENVIRONMENT_FAILURE` — the required runtime precondition (open gate with a
positive scrcpy virtual display) is absent. No `NEW_REGRESSION` was found.

Physical hidden-display association remains `UNVERIFIED`; no Phase 3D-E or 3D-F
acceptance evidence was produced.

## Stop condition and required authorization

Resolving the blocker requires running the protected gate with `-Action open`
(and later `-Action close`), which is outside the authorized scope for this
execution. Per the governing constraint that the gate is not rewritten or
bypassed, Phase A stops here.

To unblock Phase 3D-E/3D-F, an authorized operator must explicitly approve and
perform the gate lifecycle, after which a fresh positive display ID must be
discovered at call time. Until then, no physical phone action or collector
instrumentation may be claimed.

## Files inspected (read-only)

- `scripts/phone-gate.ps1`
- `src/alan/tools/phone_transport.py`
- `logs/phone-gate.log`
- `logs/scrcpy.out.log`
- `logs/scrcpy.err.log`
- `docs/ALAN_DEVICE_INTEGRATION_MASTER_ROADMAP.md`
- `docs/ALAN_DEVICE_INTEGRATION_FINAL_REPORT.md`
- `docs/PHASE_3D_E_PHYSICAL_VALIDATION_REPORT.md`
- `docs/PHASE_3D_F_END_TO_END_PHONE_VALIDATION_REPORT.md`

## Changes made

None. No source, configuration, gate, device, PhoneBox, or Iriun state was
changed.
