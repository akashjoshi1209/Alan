# Phase 4 Iriun/Webcam Integration Report

Date: 2026-11-23  
Repository: `C:\work\Alan`  
Branch: `python-core`  
Authorized device context: existing Iriun Webcam process; no Iriun configuration changes

## Status

**PARTIAL**

Source integration gaps were closed and a bounded physical frame capture succeeded, but stable Iriun identity and end-to-end vision-model delivery were not physically verified.

## Scope inspected

- `src/alan/camera/manager.py`
- `src/alan/vision/engine.py`
- `src/alan/tools/vision.py`
- `src/alan/runtime.py`
- `src/alan/config.py`
- `src/alan/models/router.py`
- `src/alan/models/routing_intelligence.py`
- `src/alan/desktop/neon_server.py`
- `tests/test_phase_3d_a_vision.py`
- `tests/tools/test_phone_grounding.py`

No files outside the repository were inspected. No Iriun configuration was changed.

## Existing architecture found

- `CameraManager` is a thread-safe single-device camera owner with DirectShow
  probing of indexes `0-9` and Iriun name hints (`src/alan/camera/manager.py:60-70`,
  `:217-312`).
- `VisionEngine` validates JPEG frames before provider delivery
  (`src/alan/vision/engine.py:395-439`) and enforces VISION capability through
  `ModelRouter` (`src/alan/models/router.py:500-524`, `:703-715`).
- `VisionTools` injects one `CameraManager` into one `VisionEngine`, keeping the
  preview and analysis paths from opening the camera twice
  (`src/alan/tools/vision.py:68-83`).
- Runtime registered `VisionTools` but did not observe `camera.enabled`, did not
  propagate `vision.min_sample_gap_seconds`, and did not close `VisionTools` on
  runtime shutdown.

## Source integration changes made

Three narrow changes were made; no new capability, transport, endpoint, or config
key was added:

1. `src/alan/tools/vision.py:63`, `:81` — `VisionTools` now accepts and passes
   `min_sample_gap_seconds` into `VisionConfig`.
2. `src/alan/runtime.py:953`, `:957` — runtime now passes the configured gap and
   registers vision tools only when both `settings.vision.enabled` and
   `settings.camera.enabled` are true.
3. `src/alan/tools/vision.py:354-358`, `src/alan/runtime.py:982` — runtime now
   appends `VisionTools` to its closeables; `VisionTools.close()` stops preview,
   stops the engine, and always releases the injected `CameraManager`. This is
   required because `VisionEngine.stop()` deliberately does not stop an injected
   camera.

## Tests added

`tests/test_phase_4_iriun_integration.py` adds mocked, offline tests for:

- configured `min_sample_gap_seconds` propagation;
- camera release on `VisionTools.close()`;
- no vision/camera tool registration when `camera.enabled=False`;
- runtime gap propagation and camera release on `runtime.close()`.

Targeted result:

```text
67 passed, 3 subtests passed in 0.72s
```

This covers `tests/test_phase_4_iriun_integration.py`,
`tests/test_phase_3d_a_vision.py`, and `tests/tools/test_phone_grounding.py`.
These are source/mocked tests, not proof of model interpretation.

## Bounded physical camera check

A single read-only capture was performed through the existing `CameraManager`
path using `prefer_iriun=True`. No model provider was called. No frame, image,
screenshot, credential, or screen text was logged. No Iriun or PhoneBox setting
was changed. No gate command was run.

Observed metadata only:

```text
irun_before=True
camera_opened=True
camera_index=2
camera_name=DSHOW
camera_path=
camera_size=640x480
frame_jpeg_magic=ffd8ff
frame_bytes=34630
frame_size=640x480
frame_timestamp_utc=True
camera_released=True
irun_after=True
camera_probe_exit=0
```

OpenCV emitted warnings that DirectShow was "generally available but can't be
used to capture by index" for several early probes; detection nevertheless
opened index `2` and captured one valid JPEG. The reported name `DSHOW` and
empty path confirm that stable Iriun identity is **not** established by the
current source. The capture does not prove that the opened device is Iriun
rather than another webcam.

No recovery action was needed: the manager released the camera and Iriun
remained running before and after the probe.

## Acceptance criteria

- [x] Existing camera/vision architecture audited.
- [x] Runtime respects camera-enabled gating.
- [x] Configured sample gap reaches the vision engine.
- [x] Camera is deterministically released on runtime shutdown.
- [x] Mocked source tests pass.
- [x] One bounded physical frame capture produced valid bounded JPEG metadata.
- [x] Iriun remained operational and no config was changed.
- [ ] Stable Iriun device identity is verified.
- [ ] End-to-end vision-model delivery with a real Iriun frame is verified.
- [ ] Desktop preview endpoint behavior is physically verified.

## Constraints observed

- No Iriun/PhoneBox configuration change.
- No gate open/close or gate status change.
- No camera frame content logged or persisted.
- No model endpoint contacted.
- No second camera manager or alternate camera path added.
- No phone display, permission, accessibility, or device setting changed.

## Known gaps

1. `_device_name_path()` still falls back to backend/name metadata; stable
   DirectShow friendly-name/device-path identity is absent
   (`src/alan/camera/manager.py:316-341`).
2. No test covers index fallback, preview/analysis contention, stop/restart, or
   shutdown release against a real camera.
3. No physical VISION provider/model call was made, so provider capability and
   payload translation remain source/mocked evidence only.
4. Phone/Iriun association from Phase 3D-E/3D-F remains blocked; Phase 4 does
   not establish that chain.

## Next safe work

Do not mark Phase 4 `COMPLETE`. Keep Iriun untouched. A later phase may verify
stable device identity and a bounded vision-model call only under an explicit
scope that permits provider traffic and avoids logging frame content.

## Final addendum (2026-11-23)

No later physical vision work was performed. Configuration inspection still
shows no active `VISION` provider/model capability declaration, and the bounded
camera probe reported generic `DSHOW` identity (`camera_index=2`, empty device
path). Phase 4 therefore remains **PARTIAL**. The final combined regression was
green (`503 passed, 130 subtests passed`, exit 0), including the previously
failing `ReloadRouterVisionTest.test_reload_router_rebinds_ami_and_vision_state`;
that is source/mocked evidence only, not proof of real Iriun-to-model delivery.
PhoneBox/Iriun were preserved during the later gate lifecycle: gate status
reported `iriun=True` before open and after close.
