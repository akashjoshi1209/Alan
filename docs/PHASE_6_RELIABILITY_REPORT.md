# Phase 6 Reliability, Monitoring, and Recovery Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
HEAD at baseline: `4d97325`

## Status

**BLOCKED**

Source-level reliability hardening is complete and mocked tests pass, but no 24/7 soak test was run because every prerequisite phase is blocked or partial.

This phase was not marked `COMPLETE`. No physical soak, restart storm, daemon
watchdog exercise, or long-running integrated-device test was performed.

## Scope inspected

- `src/alan/runtime.py`
- `src/alan/core/events.py`
- `src/alan/core/daemon.py`
- `src/alan/core/scheduler.py`
- `src/alan/memory/observer.py`
- `src/alan/supervisor.py`
- `src/alan/tools/phone_transport.py`
- `src/alan/tools/phone_autonomy.py`
- `src/alan/tools/phone.py`
- `src/alan/tools/vision.py`
- `src/alan/vision/engine.py`
- `src/alan/camera/manager.py`
- `src/alan/telegram.py`
- `src/alan/chatfeed.py`
- `src/alan/assistant.py`
- `src/alan/desktop/window_neon.py`
- `src/alan/desktop/neon_server.py`
- existing phone, vision, daemon, scheduler, and core tests

## Existing lifecycle behavior found

- `AlanRuntime.close()` stops the scheduler, kills phone tasks at their next
  checkpoint, closes registered closeables in reverse order, and closes the tool
  registry.
- `EventBus.subscribe()` returns an unsubscribe callable; `ChatFeed` and
  `TelegramBridge` store and clear theirs, but runtime discarded the trace and
  memory-observer unsubscribers.
- `Scheduler.stop()` joins only its loop thread. Active workers continue to
  their own timeout and timed-out workers are abandoned, not cancelled.
- `PhoneTransport` pins the serial, clamps timeouts, tracks ADB subprocesses,
  bounds the collector queue, and kills tracked processes on close. Those
  counters were not visible in health output.
- `VisionEngine` deliberately does not own an injected camera; the Phase 4
  change made `VisionTools.close()` release it, and it is now a runtime
  closeable.
- `Daemon` has a stop flag, lock cleanup, heartbeat, and a five-consecutive-
  failure stop. `Supervisor` had bounded backoff but no explicit restart cap.
- `runtime.status()` reported configuration and high-level component notes but
  no camera/vision, collector-queue, ADB-process, scheduler-worker, daemon, or
  supervisor health snapshot.

## Source changes made

All changes are read-only health reporting or deterministic cleanup; no new
loop, probe, process, transport, permission, or recovery action was added.

1. `src/alan/runtime.py`
   - Runtime now stores bus unsubscribe callables from `JsonlTrace.attach()` and
     `MemoryObserver.attach()`.
   - `close()` is idempotent, detaches listeners before tearing down owners, and
     still closes every closeable and the registry.
   - `status()` now includes a `reliability` snapshot built only from state
     already held by owned components. No probe or process start is involved.
2. `src/alan/core/scheduler.py`
   - `health_snapshot()` reports tracked, live, and stale worker records,
     `last_tick_at`, timeout, and running state without joining or cancelling
     workers.
3. `src/alan/tools/phone_transport.py`
   - `health_snapshot()` reports pinned serial, closed state, active ADB
     processes, queued payloads, queue capacity, and dropped payloads.
   - Queue-full intake now increments the dropped counter.
4. `src/alan/tools/vision.py`
   - `health_snapshot()` reports vision/camera/preview state and camera identity
     metadata. It never captures a frame or calls a model.
5. `src/alan/supervisor.py`
   - Added `MAX_RESTART_ATTEMPTS = 3`, a persisted `restart_streak`, and a
     circuit-breaker state in `status()`.
   - Automatic monitor restarts are capped. A single healthy poll no longer
     clears the streak; `STABLE_HEALTH_SECONDS = 60.0` of continuous healthy
     polls is required, or an explicit operator start.
   - Persisted `healthy_since` records the start of the current uninterrupted
     healthy run. Runtime exit and automatic restart clear the stability window;
     automatic restarts still increment the streak. Legacy state files without
     the field load with the default.

`runtime.status()` reports daemon/supervisor as not owned by `AlanRuntime`
rather than guessing their state from files or processes. Their own CLI status
commands remain the authority.

## Tests added

`tests/test_phase_6_reliability.py` covers:

- trace and observer unsubscribers are invoked exactly once on repeated close;
- `status()` exposes the reliability snapshot and does not claim daemon or
  supervisor ownership;
- scheduler worker counts are read-only and correct for mixed live/stale
  records;
- phone transport health counters report pinned serial and released state;
- vision health snapshot performs no capture and no model call;
- the supervisor stops automatic restart at the cap, exposes an open circuit,
  and clears the circuit state and stale reason on an explicit operator start;
- a momentary healthy poll does not clear `restart_streak`, while a full
  stability window does;
- runtime exit clears the persisted stability window;
- legacy persisted state without `healthy_since` preserves existing fields.

No test uses ADB, Gradle, a real camera, a model provider, a gate command, or a
network call.

## Verification results

Compile check:

```text
python -m compileall -q src/alan tests
exit 0
```

Combined mocked suite:

```text
python -m pytest -q --tb=short \
  tests/test_phase_6_reliability.py \
  tests/test_phase_4_iriun_integration.py \
  tests/test_phase_3d_a_vision.py \
  tests/test_core.py \
  tests/test_daemon.py \
  tests/test_scheduler.py \
  tests/tools/test_phone_transport.py \
  tests/tools/test_phone_grounding.py \
  tests/tools/test_phone_autonomy.py \
  tests/test_phase_3d_c_collector_pipeline.py \
  tests/tools/test_phone_display_collector.py \
  tests/test_phase_3d_d_transport_bridge.py
499 passed, 130 subtests passed in 13.16s
```

Fresh verification at 2026-11-23 09:52 superseded that historical result after
`src/alan/runtime.py` was modified externally at 09:52:43. The Phase 6 file
returned `2 failed, 9 passed`, and the full targeted combined suite returned
`10 failed, 489 passed, 130 subtests passed in 12.88s`. Nine failures were
`NameError: ModelIntentResolver` in `_build_ami_components()`; the tenth was
`ReloadRouterVisionTest.test_reload_router_rebinds_ami_and_vision_state`.
Classification: `NEW_REGRESSION`, outside this execution's Phase B/G edits and
left unfixed because concurrent work in `runtime.py` is active.

Earlier combined reliability run: `419 passed, 106 subtests passed in 12.35s`.

Earlier Phase 4 targeted run:

```text
67 passed, 3 subtests passed in 0.72s
```

Full local suite was also attempted. Unfiltered collection stopped on three GUI
test modules importing PySide6, which is declared as `PySide6-Essentials==6.8.3`
in `requirements.txt` but is not installed in the active interpreter. With those
three modules excluded, the result was `2 failed, 2092 passed, 287 subtests
passed in 273.48s`. Both failures were lazy PySide6 imports from
`tests/test_neon_mic_flow.py`. Classification: `ENVIRONMENT_FAILURE`, not
`NEW_REGRESSION`. No dependency was installed or changed to hide the result.
This result predates the concurrent `runtime.py` change and is not a current
green baseline.

Logs:

- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_final_full_tests.log`
- `C:\Users\joshi\AppData\Local\Temp\opencode\alan_final_full_tests_no_pyside.log`

These are source/mocked results, not physical reliability evidence.

## Physical soak status

The required sequential soak ladder was **not started**:

```text
1h -> review -> 4h -> review -> 8h -> review
```

Reasons:

- Phase 3D-E is blocked: no positive hidden virtual display. The official
  Gradle 8.7 build now succeeds locally, but no APK was installed.
- Phase 3D-F is blocked because it depends on 3D-E.
- Phase 5 is blocked because no authoritative PhoneBox protocol or adapter
  exists.
- Phase 4 is `PARTIAL`: a bounded frame was captured, but stable Iriun identity
  and end-to-end model delivery are unverified.
- No integrated device chain exists that could be soaked safely or honestly.

No thresholds were declared for a run that never started, and no soak was
continued after a failure. No concurrent soak test was started.

## Acceptance criteria

- [x] Reliability lifecycle, cancellation, and shutdown paths audited.
- [x] Event-bus subscription ownership made explicit for runtime-owned listeners.
- [x] Read-only reliability snapshot added to `runtime.status()`.
- [x] Supervisor automatic restart bounded by an explicit cap.
- [x] Supervisor restart streak requires a stable-health window, not one healthy poll.
- [x] Collector queue drops and ADB/process state made observable.
- [x] Mocked source tests pass.
- [ ] Daemon and supervisor state aggregated into one operator view.
- [ ] Scheduler worker cancellation or explicit hung-worker accounting.
- [ ] Stable Iriun identity and end-to-end vision delivery physically verified.
- [ ] 1h, 4h, and 8h soak tests completed in sequence with reviews.
- [ ] Recovery behavior validated under real integrated load.

## Known gaps

1. `AlanRuntime` still does not own or query the daemon or supervisor; their
   CLI status remains separate.
2. Scheduler timeouts still abandon workers; the snapshot makes this visible
   but does not change the policy.
3. Supervisor restart cap and stable-health clearing are scoped to monitor state
   and explicit starts; they are not a general process-supervision rewrite.
4. There is no unified ownership record spanning runtime, desktop, and sidecar
   resources.
5. No physical evidence exists for long-running operation, recovery, or
   restart behavior.

## Constraints observed

- No new background reliability loop, no uncontrolled restart behavior.
- No ADB, Gradle, build, install, gate, device, PhoneBox, Iriun, camera-model,
  or physical soak operation in this phase.
- No arbitrary shell execution, permission change, or stale-observation
  promotion.
- No repository history operation, stage, commit, push, merge, branch switch,
  reset, clean, revert, or worktree creation.

## Next safe work

Keep this phase `BLOCKED` until 3D-E/3D-F, Phase 4 identity, and Phase 5 have a
safe physical chain. Then define measurable thresholds in writing before each
soak step and run `1h -> review -> 4h -> review -> 8h -> review` sequentially,
stopping at the first failure.

## Final addendum (2026-11-23)

Four previously uncovered source gaps now have offline tests in
`tests/test_phase_6_reliability.py`:

1. Collector queue-full drops increment `dropped_collector_payloads`.
2. A closed `PhoneTransport` rejects collector intake with `PhoneDisconnected`
   instead of silently accepting payloads. This fail-open seam was fixed in the
   existing intake path; no new transport was added.
3. Short healthy windows in a supervisor restart storm do not clear
   `restart_streak`; the circuit opens at `MAX_RESTART_ATTEMPTS`.
4. A live-but-hung scheduler worker is reported by `health_snapshot()` without
   joining or cancelling it.

```text
focused reliability/bridge/collector tests: 71 passed, 24 subtests passed
python -m compileall -q src/alan tests: exit 0
combined regression: 503 passed, 130 subtests passed, exit 0
pytest duration 12.36s; wall duration 13.14s
```

These are source/mocked results. No 1h, 4h, or 8h interval was started, so no
uninterrupted runtime duration is claimed and Phase 6 remains **BLOCKED**. The
sequential ladder and written thresholds remain required before any soak claim.
