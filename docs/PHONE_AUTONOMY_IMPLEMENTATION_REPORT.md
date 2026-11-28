# Phone Autonomy — Phase 2 Implementation Report

Date: 2026-11-22
Project: `C:\work\Alan` (Alan)
Target device: OPPO CPH1938, Android 11, ADB serial `QCAENF75C65P8SPB`

This report separates **mocked evidence** (unit/regression suites) from **physical
evidence** (the real device while the phone gate was open). It does not claim that
a mocked test proves physical-device behavior, and it does not claim any test
result that was not observed.

## 1. Objective and final status

Phase 2 adds bounded, observable, phone-specific autonomous multi-step task
execution on top of the existing Phase 1 phone integration. The implementation
adds one new registered capability, `phone.task`, which accepts an explicit goal
and a bounded step list, executes each step through the existing `ToolRegistry`,
observes the hidden display before and after each action, and returns a canonical
structured result.

Final status: **implemented and validated with focused mocked tests and one
harmless physical validation pass**. No commit was created. All unrelated
pre-existing Git modifications were left in place.

The gate was opened for physical validation and closed again. Final gate status
was `hidden-display=` (blank), `scrcpy-process=False`, `phonebox-agent(8765)=True`,
`iriun=True`.

## 2. Scope and non-goals

In scope:

- Reuse the existing `ToolRegistry`, `PermissionGate`, `RiskLevel`, `RuleSet`,
  `ActionRule`, `GuardSet`, `ScopedTools`, agent allow-lists, `ApprovalQueue`,
  `EventBus`, phone logging and `PhoneSafeEventBus` redaction.
- Add a bounded task executor, global pause/kill/resume control, action audit
  log, verification states, recovery budget and local CLI/desktop control.
- Add mocked tests and a harmless physical validation.

Not in scope / not done:

- No new permission system, event bus, scheduler, planner or vision system.
- No process termination and no PhoneBox, Iriun, scrcpy (except via the existing
  gate script's normal close), or unrelated service termination from task code.
- No changing the pinned serial, no display `0`, no `shell=True`, no package
  installation, sign-in, messages, posts, purchases, account changes, HOME key,
  `phone.home`, `phone.text` or `phone.locate` execution.
- No commit and no modification of the phone gate script.

## 3. Files created or changed

New files:

| File | Purpose |
| --- | --- |
| `src/alan/tools/phone_autonomy.py` | `PhoneTaskExecutor`, `PhoneControl`, `PhoneTaskTools`, `PhoneActionLogger`, audit vocabulary, block/loop detectors, recovery and control state. |
| `tests/tools/test_phone_autonomy.py` | 25 mocked tests for execution, safety, budgets, control, logging, redaction, recovery, config and runtime wiring. |
| `docs/PHONE_AUTONOMY_IMPLEMENTATION_REPORT.md` | This report. |

Modified files:

| File | Change |
| --- | --- |
| `src/alan/config.py` | Extended `PhoneSettings` with autonomy fields and bounded `[phone]` overlay parsing. |
| `src/alan/runtime.py` | Constructs control/executor/provider; registers `phone.task` only when enabled; adds status, pause/kill/resume and kill-on-close. |
| `src/alan/tools/phone.py` | Hardened `PhoneSafeEventBus` masking for `goal`, `steps`, `session_id` and generic `goal` arguments; uses configured phone action rate limit. |
| `src/alan/core/planner.py` | Adds explicit-only `phone_task` → `phone.task` capability mapping. No heuristic planner rule emits it from prose. |
| `src/alan/core/orchestrator.py` | Adds the matching explicit-only capability handler mapping. |
| `src/alan/cli.py` | Adds `/phone status|pause|kill|resume`. |
| `src/alan/desktop/window.py` | Adds desktop help entries for `/phone` controls. |

## 4. Task surface and execution path

`phone.task` is a gated `MEDIUM_RISK` capability from provider `phone_autonomy`.
Its input is:

```json
{
  "goal": "short operator-readable goal",
  "steps": [
    {"tool": "phone.open_app", "arguments": {"package": "safe.package"}}
  ],
  "session_id": "optional"
}
```

The flow is:

1. Receive `goal` and an explicit `steps` list.
2. Validate scope: autonomy enabled, no nested task, valid goal/step shape.
3. Create a task context with a stable `phone_task_...` ID and monotonic start time.
4. Inspect phone state through `phone.state`, `phone.ui_tree`, `phone.screenshot`.
5. Execute each allowed action through `ScopedTools` → `ToolRegistry` →
   `PermissionGate`.
6. Observe the hidden display again after every action.
7. Verify a before/after UI or screenshot fingerprint change; ADB exit code `0`
   alone is never treated as proof.
8. Stop on complete / blocked / failed / paused / cancelled.
9. Return a canonical structured result.

Only these autonomous actions are allowed:

- `phone.tap`
- `phone.swipe`
- `phone.open_app`
- `phone.back`
- `phone.key` with `name=BACK` only

Observation tools are `phone.state`, `phone.ui_tree` and `phone.screenshot`;
recovery may also use `phone.devices`.

## 5. Canonical result and verification states

Every task result contains:

- `ok`, `status`, `reason`, `task_id`, `session_id`
- `action_count`, `success_count`, `failure_count`, `recovery_attempts`
- `verification`, `pause_status`, `kill_status`
- `diagnostics`, `actions`, `duration_ms`

`status` and `verification` use only:

- `EXECUTED_VERIFIED`
- `EXECUTED_UNVERIFIED`
- `FAILED`
- `BLOCKED`
- `PAUSED`
- `CANCELLED`

No raw goal text is echoed in results. `phone.task.started` emits only
`goal_length` and step count.

## 6. Reuse of the existing permission architecture

No parallel permission system was introduced. The executor never calls a phone
handler directly. It builds a `ScopedTools` view restricted to the autonomous
action set and a `MEDIUM_RISK` ceiling, then calls `ToolRegistry.invoke()`, which
applies the original gate, rules, guards, approval requirements and events.

Denials propagate as fixed categories such as `permission_denied`,
`confirmation_required`, `sensitive_package`, `action_not_allowed` or
`sensitive_argument`. Existing HIGH_RISK/FORBIDDEN and agent restrictions remain
unchanged; no deny rule is silently elevated or removed.

No genuine permission-architecture limitation was found. Capability denial and
argument-level denial are expressible with `RuleSet`/`ActionRule` and `GuardSet`.
UI sensitivity detection is intentionally executor-side and fails closed because
it depends on observed window text, not on a tool argument.

## 7. Package, argument and UI safety boundaries

Blocked package families include:

- banking, UPI, payment, wallet, transfers, finance, investment, trading and
  insurance
- Android settings, installer, provisioning, credentials, accounts and GMS/Vending
- device-admin, factory-reset, bootloader, developer-options and permission flows
- password, credential, account, login and auth packages
- messaging, social, mail, SMS/MMS and contacts packages

Argument checks reject secret-like keys such as `text`, `message`, `value`,
`password`, `credential`, `token`, `secret`, `api_key` and `authorization`.
`phone.key` is limited to BACK.

UI windows are scanned for sensitive titles/attributes using a fixed pattern set.
A match produces `BLOCKED` with fixed reason `sensitive_ui` or
`sensitive_package`; the matched text is never logged.

## 8. Budgets and monotonic accounting

Defaults:

| Budget | Default |
| --- | ---: |
| Max actions per task | 40 |
| Actions per minute | 30 |
| Max task duration | 600 s |
| Consecutive failures | 3 |
| Repeated identical actions | 3 |
| Recovery attempts | 3 |

Timing uses `time.monotonic()`. The rate-limit deque is executor-wide, not
per-task, so finishing one task and starting another cannot reset it. Failed and
successful actions both count toward action and rate budgets. Task IDs are
preserved across pause/kill/recovery paths.

## 9. Loop detection

The executor records two deterministic signatures:

- an action signature from tool name, safe arguments, success state, fixed error
  category and output shape
- a state signature from the action plus display ID, UI hash and screenshot hash

Reaching the configured repetition threshold stops the task with
`BLOCKED` / `repeated_action`. This distinguishes a repeated tap that does not
change state from a transition caused by a live clock.

## 10. Verification contract

Before each action the executor captures:

- hidden display ID
- UI-tree fingerprint
- screenshot file fingerprint
- sensitive-UI detection result
- observation error category

It refuses to act when the initial observation is unavailable. After each action
it captures the same observations and counts the action as verified only when a
UI or screenshot fingerprint changed. With the default
`require_action_verification=true`, an unverified action stops the task as
`FAILED` / `action_unverified`. When explicitly disabled, it may finish as
`EXECUTED_UNVERIFIED`, but ADB success is still never reported as verification.

## 11. Bounded recovery

Recoverable fixed categories are `disconnected`, `display_missing`, `timeout`,
`adb_error` and `phone_error`. Recovery is stop → diagnostics → device identity
check → gate/state check → display rediscovery → observation/sensitivity check →
verification → resume only if task state is valid.

There is no device switching, no display `0`, no unlimited display search and no
automatic restart of PhoneBox, Iriun or PhoneBox-related services. Exhausting the
recovery budget stops the task with `recovery_exhausted`.

## 12. Global pause, kill and resume

`PhoneControl` uses an `RLock` and shared state for all tasks and all control
surfaces.

- Pause stops new actions immediately. Observations remain allowed so a safe
  stopping state can be recorded.
- Kill aborts tasks at the next checkpoint, cancels further actions, and remains
  latched until explicit resume.
- Resume explicitly clears both pause and kill.
- A paused/killed executor reports `PhoneTaskTools.available() == False`, so a
  stopped control surface cannot offer new tasks.
- `AlanRuntime.close()` sets kill before closing closeables. It never terminates
  an unrelated process.

Operator surfaces:

```text
/phone status
/phone pause
/phone kill
/phone resume
```

## 13. Audit logging and event redaction

Autonomous action log: `C:\work\Alan\logs\phone-actions.jsonl`.

Each action append includes:

- timestamp, `task_id`, `session_id`
- tool name, target package, dynamic display ID
- action count, risk level, duration
- success/failure, verification status
- pause and kill status
- recovery attempt and fixed error category

No secret, private message content, raw goal, raw exception text or unnecessary
typed text is persisted. `PhoneSafeEventBus` masks `text`, `message`, `value`,
`goal`, `steps` and `session_id` on phone task tool-start and permission-request
events. Audit logging failures are swallowed rather than leaking into task
results.

## 14. Configuration

Autonomy remains disabled by default.

```toml
[phone]
enabled = true
autonomy_enabled = false
global_pause = false
max_actions_per_task = 40
max_actions_per_minute = 30
max_task_duration_seconds = 600.0
max_consecutive_failures = 3
max_repeated_actions = 3
max_recovery_attempts = 3
logging_enabled = true
require_action_verification = true
```

The overlay clamps all budgets. `serial` is still pinned in code to
`QCAENF75C65P8SPB`; a configured serial cannot redirect the tools. There are no
security-sensitive control switches exposed as LLM arguments.

## 15. Mocked evidence

Commands and observed results:

```text
python -m pytest tests/tools/test_phone_autonomy.py tests/tools/test_phone.py -q
43 passed in 1.21s

python -m pytest -q --ignore=tests/test_desktop_neon_speech.py --ignore=tests/test_desktop_speech.py
2 failed, 1812 passed, 252 subtests passed in 235.33s
```

The two broader-suite failures are pre-existing environment failures in
`tests/test_neon_mic_flow.py::SidecarLogCaptureTest`; both import
`alan.desktop.window_neon`, which requires the unavailable `PySide6` package.
A plain `python -m pytest -q` also aborts collection on two other `PySide6`
imports in `tests/test_desktop_neon_speech.py` and `tests/test_desktop_speech.py`.

Focused mocked coverage includes:

- successful bounded execution with before/after fingerprint verification
- all canonical statuses and fixed reasons
- package-level and UI-level blocking
- action allow-list, BACK-only key restriction and secret-argument rejection
- permission rules and guards still applying through the registry
- action, failure, duration and rate budgets
- identical-action and stable-state loop detection
- recovery sequence and recovery-limit stop
- pause/kill/resume semantics, including no new task after kill
- logging fields, goal/session redaction and event masking
- config overlay parsing and clamping
- runtime registration only when autonomy is enabled
- explicit-only planner/orchestrator capability mapping, with no prose rule that
  emits `phone_task`

Earlier implementation checks also passed:

```text
ast ok
import ok True
```

## 16. Physical evidence

The gate was opened only for harmless validation:

```text
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status   (closed baseline)
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action open
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action close
powershell -File C:\work\Alan\scripts\phone-gate.ps1 -Action status   (restored)
```

Observed:

- Device confirmed: serial `QCAENF75C65P8SPB`, model `CPH1938`, state `device`,
  authorized `true`.
- Display discovered dynamically: hidden display `7`, name `scrcpy`. No display
  ID was assumed and display `0` was never targeted.
- Screenshot succeeded: valid PNG, `display_id=7`, 15,197 bytes.
- Pause before a task produced
  `PAUSED / control_paused`, `action_count=0`.
- Resume returned `effective_state=running`.
- One harmless task opened `com.wssc.simpleclock` on the hidden display and
  produced `EXECUTED_VERIFIED / completed`, `action_count=1`,
  `success_count=1`.
- Kill produced `CANCELLED / control_killed`, `action_count=0`.
- A second immediate task attempt also returned
  `CANCELLED / control_killed`, confirming kill cannot continue until explicit
  resume.
- Explicit resume cleared kill; `AlanRuntime.close()` then set kill again as
  designed.
- The autonomy log contained exactly one action entry, for the verified
  `phone.open_app` action, with required audit fields including display `7`,
  target package, action count, risk level, duration, verification, pause/kill
  status, recovery attempt and error category.
- Final gate status: hidden display blank, `scrcpy-process=False`, PhoneBox agent
  on 8765 still `True`, Iriun still `True`.

No messages, posts, purchases, account changes, installs, settings changes,
HOME key, `phone.home`, `phone.text` or `phone.locate` were used. No process was
terminated by the autonomy runtime.

## 17. Limitations, blocked items and operating notes

Known blocked or deferred items:

- `phone.text`: returns OK but verifiable insertion was not demonstrated on a
  safe disposable field; unavailable to autonomous tasks.
- `phone.home` and `phone.key(HOME)`: virtual-display-only input isolation is
  unproven; unavailable to autonomous tasks.
- `phone.locate`: deferred; no separate vision system was introduced.

Operational notes:

- Keep `autonomy_enabled=false` unless bounded tasks are explicitly wanted.
- Open the bridge only with `scripts/phone-gate.ps1 -Action open`; Alan does not
  open or close the gate.
- Use `/phone status` before a run and `/phone pause` or `/phone kill` if an
  operator needs to stop work. Only `/phone resume` clears kill.
- Treat `EXECUTED_UNVERIFIED` as non-proof. Only `EXECUTED_VERIFIED` means the
  observed hidden-display state changed.
- Review `logs/phone-actions.jsonl` for the fixed-vocabulary action trail.
- All changes are uncommitted. The repository had many unrelated pre-existing
  modifications; none were reverted, deleted or committed as part of this work.
