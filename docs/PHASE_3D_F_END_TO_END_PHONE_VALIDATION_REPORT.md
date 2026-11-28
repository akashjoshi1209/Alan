# Phase 3D-F End-to-End Phone Operation Validation Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Authorized device: `QCAENF75C65P8SPB`

## Status

**BLOCKED**

**Current status:** `BLOCKED`. Phase 3D-F requires a fresh, real `VERIFIED`
collector payload with safe geometry. In the later authorized execution, a
positive virtual display was discovered, APKs were installed, and the transport
bridge produced a correlated physical payload, but the collector reported
`UNAVAILABLE` / `NO_TARGET_WINDOWS`. No allowlisted phone action was performed.
`autonomy_enabled=False` and `collector_bridge_enabled=False` were preserved.

Historical baseline, retained for evidence:

> Phase 3D-F physical action tests require Phase 3D-E to pass. Phase 3D-E is blocked because no positive hidden virtual display exists and the authorized Gradle wrapper build failed.
>
> No physical phone action was performed. No collector bridge was enabled. Autonomy remains disabled.

## Scope inspected

- `src/alan/tools/phone_autonomy.py`
- `src/alan/tools/phone_transport.py`
- `src/alan/tools/phone_display_collector.py`
- `src/alan/tools/phone_grounding.py`
- `src/alan/tools/phone.py`
- `src/alan/runtime.py`
- `src/alan/config.py`
- `tests/test_phase_3d_c_collector_pipeline.py`
- `tests/test_phase_3d_d_transport_bridge.py`
- `tests/tools/test_phone_autonomy.py`
- Phase 3C/3D-C/3D-D reports and the Phase 3D-E blocker report

## Pipeline preservation

The source pipeline remains:

`PhoneTransport → DisplayCollector → PhoneGrounding/GroundingResolver → PhoneTaskExecutor → ScopedTools → ToolRegistry → PermissionGate`

No alternate path was added. PhoneBox was not used as an execution path. No new action type was added.

## Source/mocked safety baseline

| Control | Evidence | Finding |
| --- | --- | --- |
| Autonomy default | `src/alan/config.py:449` | `autonomy_enabled=False`. |
| Bridge default | `src/alan/config.py:453` | `collector_bridge_enabled=False`; no config override exists. |
| Exact allowlist | `src/alan/tools/phone_autonomy.py:39-41`, `:907-908` | Only `tap`, `swipe`, `open_app`, `back`, `key`. |
| BACK-only key | `src/alan/tools/phone_autonomy.py:915-920` | Non-BACK keys and sensitive packages refused. |
| No text/HOME/locate | `src/alan/tools/phone_autonomy.py:1157` and existing schema | Explicitly refused/unavailable. |
| Gate before execution | `src/alan/tools/phone_autonomy.py:382-390` | Disabled autonomy returns `BLOCKED/autonomy_disabled` before any step. |
| Verified observation required | `src/alan/tools/phone_autonomy.py:609-643`, `:849-881` | Validated actionable collector payload and exact correlation/display checks mandatory. |
| Grounding authority | `src/alan/tools/phone_grounding.py:707-762` | `VALIDATED` only with verified association, unique match, and real bounds. |
| Coordinate containment | `src/alan/tools/phone_autonomy.py:779-782`, `:867-881` | Every coordinate must lie inside verified bounds and display dimensions. |
| Sensitive UI screening | `src/alan/tools/phone_autonomy.py:410`, `:768-770`, `:990`, `:1026-1049` | Sensitive category blocks the task. |
| Pause/kill semantics | `src/alan/tools/phone_autonomy.py:187-247`, `:505-545`, `:1130-1133` | Pause blocks; kill cancels and stays latched until explicit resume. |
| Result states | `src/alan/tools/phone_autonomy.py:50-55`, `:503-535` | `EXECUTED_VERIFIED`, `EXECUTED_UNVERIFIED`, `FAILED`, `BLOCKED`, `PAUSED`, `CANCELLED` retained. |
| Budgets and repeated failures | `src/alan/tools/phone_autonomy.py:375-378`, `:418`, `:883-885`, `:497-502` | Executor-wide rate limiting, monotonic action budgets, and consecutive-failure limits retained. |
| Redacted logging | `src/alan/tools/phone_autonomy.py:462-492`, `:998-1008` | Fixed categories/shape-only projections; no raw screen text emitted. |

The existing mocked suites cover pre/post observation, queue intake, fail-closed
rejection, correlation/display/timestamp conflicts, queue overflow, category
allowlisting, and unchanged action allowlist. They do not prove physical
success.

## Physical validation

Not performed.

Reason: Phase 3D-E did not establish a positive hidden virtual display. The
read-only preflight found only physical display `0` and
`gate hidden-display= scrcpy-process=False`. The collector APKs were later built
locally with the pinned official Gradle 8.7 wrapper, but no approval scope or
positive display exists for installation. Therefore:

- collector and androidTest APKs were built locally, but no APK was installed;
- no instrumentation was run;
- no correlated observation was obtained;
- no grounded target could be validated;
- no physical `tap`, `swipe`, `open_app`, `back`, or `key(BACK)` was executed.

Using display `0` or a manufactured display ID would violate the authorization
boundaries, so no workaround was attempted.

## Acceptance criteria

- [ ] Observation-to-grounding-to-execution pipeline physically verified.
- [ ] Every permitted action verified by a fresh correlated observation.
- [ ] Unverified observations never authorize actions (source/mocked evidence only).
- [ ] Pause, kill, cancellation, budget, sensitive-package, and permission controls physically verified.
- [ ] Logs remain redacted (source/mocked evidence only).
- [ ] Phase 3D-E acceptance criteria pass.

## Known blockers

1. Phase 3D-E is blocked: no positive hidden virtual display.
2. Authorized wrapper build blocked by Gradle 8.7 download timeout.
3. Physical action validation is prohibited until Phase 3D-E passes.

## Next safe work

Do not start physical 3D-F tests. Keep autonomy and collector bridge disabled.
Continue with independent source-only work for Phases 4–6 where safe, and update
this report if prerequisites are later satisfied.

## Final addendum — later authorized execution (2026-11-23)

The historical blocker statements above are preserved. The later execution
resolved the display/build prerequisites but could not produce `VERIFIED`
geometry:

- Dynamic discovery found virtual display `11`; the protected gate was opened
  and later closed with verified cleanup.
- Both final APKs were installed with `-s QCAENF75C65P8SPB`; hashes are in the
  Phase 3D-E final addendum.
- Unmodified `PhoneTransport` received one correlated physical payload with
  `association_status=UNAVAILABLE`, `collector_status=NO_TARGET_WINDOWS`, zero
  observations, and zero target windows.
- No `tap`, `swipe`, `open_app`, `back`, or `key(BACK)` was executed; no display
  `0` fallback, shell hierarchy, or privileged UI automation was used.
- Final settings recheck: `autonomy_enabled=False`,
  `collector_bridge_enabled=False`; no `[phone]` override exists.
- Final combined regression: `503 passed, 130 subtests passed`, exit 0;
  focused gate suite `36/36`.

Phase 3D-F remains **BLOCKED**; the guarded execution path was not exercised on
physical evidence.
