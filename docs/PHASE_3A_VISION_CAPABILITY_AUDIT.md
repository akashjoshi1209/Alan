# Phase 3A — Vision Capability Audit

Date: 2026-11-22  
Project: `C:\work\Alan` (Alan)  
Target context: OPPO A9 2020 / CPH1938 / Android 11 / ADB serial `QCAENF75C65P8SPB`  
Phase status: **complete, read-only**. No source files were modified. No tests were run. No physical-device actions were performed.

This report records what the source code actually implements. Any future work is
marked `PROPOSED` and is not part of Phase 3A.

## Status legend

| Label | Meaning |
| --- | --- |
| `IMPLEMENTED` | Confirmed directly in the inspected source. |
| `MISSING` | Searched for and not found in the inspected source. |
| `PROPOSED` | Design recommendation only; not implemented. |
| `CONSTRAINT` | Existing restriction that must remain in force. |
| `RISK` | Reliability or security concern grounded in the inspected code. |

## 1. Scope

This audit covers:

- `src/alan/vision/`
- `src/alan/camera/`
- `src/alan/tools/vision.py`
- direct `VisionEngine` call sites
- the existing model-routing/client architecture used by vision
- phone observation interfaces relevant to a future screenshot-to-vision bridge

It does **not** implement a new vision engine, a new model router, a new transport,
a new permission system, or a new execution pipeline. It does not enable phone
autonomy and does not change `scripts/phone-gate.ps1`.

## 2. Files and classes inspected

### Vision and camera

| File | Classes / symbols inspected |
| --- | --- |
| `src/alan/vision/__init__.py` | Public re-exports. |
| `src/alan/vision/engine.py` | `VisionObservation`, `VisionConfig`, `VisionEngine`, `look`, `analyze_frame`, `_acquire_frame`, `_analyze_frame`, `_select_vision_model`, `_frame_to_data_uri`, `status`. |
| `src/alan/camera/__init__.py` | Public re-exports. |
| `src/alan/camera/manager.py` | `CameraDevice`, `Frame`, `CameraManager`, `start`, `capture_frame`, `stop`, `device`, `list_devices`. |
| `src/alan/tools/vision.py` | `VisionTools`, its eight `ToolSpec`s, `_analyze`, `_capture_frame`, preview buffer handling. |

### Model routing and clients

| File | Classes / symbols inspected |
| --- | --- |
| `src/alan/interfaces/model.py` | `ModelCategory`, `ModelProvider`, `RoutedModel`, `UnavailableModel`, `as_model_provider`, `_infer_categories`, `_redact_messages`. |
| `src/alan/llm/base.py` | `Provider.chat`, `Provider.stream`. |
| `src/alan/llm/cloud.py` | OpenAI-compatible and Anthropic image handling. |
| `src/alan/llm/local.py` | Ollama image handling and probe logic. |
| `src/alan/models/router.py` | `RoutingRequest`, `eligible`, `complete`, `stream`, failover, retries, circuit breaker. |
| `src/alan/models/routing_intelligence.py` | `resolve_once`, category-to-capability mapping. |
| `src/alan/models/capability_manager.py` | Tri-state capability metadata. |
| `src/alan/models/model_registry.py`, `src/alan/models/provider_registry.py` | Default capability categories and provider registry. |
| `src/alan/provider_setup.py`, `src/alan/config.py`, `src/alan/core/model_intent_resolver.py`, `src/alan/runtime.py` | Provider construction, vision settings, runtime wiring. |

### Phone observation references

| File | Symbols inspected |
| --- | --- |
| `src/alan/tools/phone_transport.py` | `PhoneTransport.screenshot`, `ui_tree`, `state`, display discovery, pinned ADB argv. |
| `src/alan/tools/phone.py` | `PhoneTools` tool specs, `phone.screenshot`, `phone.ui_tree`, `PhoneSafeEventBus`. |
| `src/alan/tools/phone_autonomy.py` | `OBSERVATION_TOOLS`, `_observe`, verification hashes, autonomous action restrictions. |

### Tests

No test file was found that references `VisionEngine`, `VisionTools`,
`VisionObservation`, `analyze_frame`, `vision.analyze`, `camera.capture_frame`, or
`.look()`. Existing model tests found were `tests/test_ami_phase1.py`,
`tests/test_ami_phase2.py`, and `tests/test_core.py`; phone tests are
`tests/tools/test_phone.py`, `tests/tools/test_phone_transport.py`, and
`tests/tools/test_phone_autonomy.py`.

`MISSING`: dedicated vision tests.

## 3. Implemented vision architecture

### 3.1 Data contracts

`IMPLEMENTED`:

- `Frame` (`src/alan/camera/manager.py:46-57`): frozen dataclass with
  `jpeg: bytes`, `size: tuple[int, int]`, `captured_at: ISO-8601 str`.
- `VisionConfig` (`src/alan/vision/engine.py:60-82`): camera index, requested
  width/height/fps, `prefer_model`, sampling interval, minimum sample gap,
  `timeout_seconds`, `keep_frames`.
- `VisionObservation` (`src/alan/vision/engine.py:40-57`): frozen dataclass with
  `captured_at`, `description: str`, `model`, `mode`, `camera`, `size`, and
  `summary`.
- `summary` is derived from the raw description by taking the first line and
  truncating to 120 characters (`src/alan/vision/engine.py:337`).

`MISSING` in `VisionObservation`: typed elements, bounding boxes, coordinates,
confidence, source kind, screenshot path, or structured JSON.

### 3.2 Inputs actually accepted

`IMPLEMENTED`:

- `VisionEngine.look(prompt: str = ...)` (`engine.py:155-178`) captures internally
  via `_acquire_frame()` and analyzes it. It has no image argument.
- `VisionEngine.analyze_frame(frame: Frame, prompt: str, *, mode: str = "on_demand")`
  (`engine.py:180-186`) is the only public method that accepts external image
  data.
- `CameraManager.capture_frame()` (`camera/manager.py:172-197`) returns JPEG bytes
  from OpenCV `cv2.VideoCapture`.
- `VisionTools._analyze()` (`tools/vision.py:249-279`) reads the shared preview
  buffer or captures a camera frame, then calls `analyze_frame`.

`MISSING`: no public API accepts a file path, raw bytes, base64 string, data URI,
PIL image, numpy array, or screenshot path as direct input to the vision path.
`_frame_to_data_uri()` (`engine.py:352-356`) is an output-to-model encoder, not an
input API.

`CONSTRAINT`: the only implemented image source is the camera pipeline. The webcam
is preferred by Iriun name hints (`camera/manager.py:69-70`, `:250`) or probed from
indexes 0-9 (`camera/manager.py:217-314`).

### 3.3 Preprocessing

`IMPLEMENTED`:

- camera property requests for width/height/fps (`camera/manager.py:132-137`,
  `:256-261`, `:289-294`)
- three warm-up frames on open (`camera/manager.py:142-143`, `:262-264`,
  `:295-297`)
- one dropped frame per capture (`camera/manager.py:180-183`)
- JPEG encoding at quality 90 (`camera/manager.py:188-190`)
- size read from `frame.shape` (`camera/manager.py:195`)
- base64 `data:image/jpeg;base64,...` construction (`engine.py:352-356`)
- text `.strip()` on model output (`engine.py:332`)
- duplicate suppression in continuous mode via `min_sample_gap_seconds`
  (`engine.py:250-253`)

`MISSING`: no resize, crop, rotate, normalize, OCR, enhancement, UI masking,
region extraction, or screenshot-specific preprocessing. `VisionConfig.width` and
`height` are capture requests, not post-processing.

`RISK`: `timeout_seconds` and `keep_frames` are declared in `VisionConfig`
(`engine.py:77`, `:82`) but are not referenced by the implementation. There is no
enforced model timeout and no frame persistence.

### 3.4 Understanding depth

`IMPLEMENTED`: generic visual description. The default prompt is
`"Describe exactly what you see in this image."` (`engine.py:155`,
`tools/vision.py:119`, `:249`), and continuous mode asks
`"Describe what is happening in this scene. Be concise."` (`engine.py:268`).

`MISSING`:

- UI understanding as a distinct capability
- object, text, button, icon, or region identification
- structured element output
- bounding boxes or coordinates
- confidence scores

`ADJACENT BUT SEPARATE`: `src/alan/tools/cua.py` performs desktop UI grounding via
the external `C:\work\agent-vision-toolkit` (`cua.py:54-68`, `:289-312`, `:598-618`).
It is not part of `VisionEngine`, is not connected to phone output, and must not be
assumed to work on the Android hidden display.

### 3.5 Model integrations used by vision

`IMPLEMENTED`:

- `VisionEngine._analyze_frame()` builds OpenAI-style content parts:
  `{"type": "text", "text": prompt}` and
  `{"type": "image_url", "image_url": {"url": data_uri}}`
  (`engine.py:307-316`).
- It routes with `RoutingRequest(category=ModelCategory.VISION, local_only=False,
  prefer=self.config.prefer_model)` (`engine.py:318-323`).
- It calls `provider.chat(messages, system=None)` directly (`engine.py:325`).
- It records the provider identity with `provider.describe()` (`engine.py:333`).
- `ModelCategory.VISION` exists (`interfaces/model.py:22-30`).
- `as_model_provider()` inferrs `VISION` from name tokens
  `("vision", "vl", "-vl", "llava", "multimodal")`
  (`interfaces/model.py:243-257`); operator-configured categories take precedence
  (`interfaces/model.py:181-185`).

`MISSING`:

- provider-specific vision handling inside `vision/`
- JSON mode or structured output requests
- vision capability validation beyond router category scoring
- a phone-to-vision bridge

`OBSERVATION`: `_select_vision_model()` and `_analyze_frame()` each call
`router.route()` independently (`engine.py:299`, `:318-323`, `:340-350`). The
first result is used only as an availability check; the second selects the actual
provider.

## 4. Model router compatibility

### 4.1 Image input mechanisms

Two mechanisms exist in source:

1. `ModelProvider.chat(..., images: Optional[Sequence[str]] = None)`
   (`interfaces/model.py:49-62`), with data-URI image support in
   `llm/base.py:58-78`, `llm/cloud.py:89-100`, `:126-137`, `:216-234`,
   `:260-277`, and `llm/local.py:157-170`, `:191-202`.
2. Pre-embedded `image_url` content parts, which is the mechanism actually used by
   `VisionEngine` (`vision/engine.py:307-316`).

`MISSING`: no production call site passes `images=`. `router.complete()` calls
`provider.chat(messages, system)` (`models/router.py:504`), and
`router.stream()` calls `provider.stream(messages, system)` (`:680`); neither
forwards images. The `images=` path therefore exists as a client-level contract,
not as a router-level API.

`RISK`: `RoutedModel` redacts message content with `redact(str(content))`
(`interfaces/model.py:260-269`). Because vision supplies a list of content parts,
those parts are stringified on the adapted chat path (`interfaces/model.py:212-213`).
This is existing behavior and needs review before sending screenshots through it.

### 4.2 Structured JSON

`MISSING`: no `response_format`, `json_schema`, Ollama `format="json"`, Anthropic
tool mode, or equivalent JSON-mode request was found in `src/`.
`ModelCapability.structured_output` exists only as metadata
(`models/capability_manager.py:51`, `:177`; surfaced at `runtime.py:361` and
`core/orchestrator.py:684`). `VisionObservation` is built from free text, not
parsed JSON.

### 4.3 Model selection and unsupported vision models

`IMPLEMENTED`:

- `ModelRouter.eligible()` scores `(prefer, specialist, priority, locality)`
  (`models/router.py:212-280`). `supports(category)` affects only the specialist
  term (`specialist = 0 if provider.supports(request.category) else 10`, `:271`).
- Availability, remote policy, and circuit-breaker state are filters (`:230-269`).
- Generic failover across candidates exists at `models/router.py:415-459` for
  `complete()` and `:658-773` for `stream()`.
- Retries are restricted to transient errors (`:810-829`). Attempt metadata and a
  `fallback` flag are returned (`:436-451`).

`MISSING`:

- no hard exclusion of models that lack vision
- no fallback triggered specifically by “selected model does not support vision”
- no probe-derived vision capability metadata from Ollama (`llm/local.py:51-91`,
  `:105-130`)
- AMI's category-to-capability map contains only `REASONING` and `CODING`
  (`models/routing_intelligence.py:161-173`); `VISION` is absent

`RISK`: a provider without a `VISION` category can still be selected for a
`VISION` request because `supports()` is a score, not an exclusion. If that
provider cannot process an image, the observable result today is a generic model
failure, not a clean “vision unsupported” outcome.

### 4.4 Metadata inconsistencies

`RISK`:

- `VisionConfig.prefer_model` is described as a vision model name
  (`config.py:425`, `engine.py:72-73`), but `RoutingRequest.prefer` is matched only
  against `provider.name` (`models/router.py:270`). A model-id value cannot match.
- `VISION_API_KEY`, `VISION_BASE_URL`, and `VISION_MODEL` settings
  (`config.py:403-426`) are read by CUA tools (`tools/cua.py:257-266`), not by
  `build_router()` (`runtime.py:560-605`).

## 5. Implemented capabilities that can be reused

| Capability | Source | Reuse value |
| --- | --- | --- |
| External-frame analysis entry point | `VisionEngine.analyze_frame` (`vision/engine.py:180-186`) | Single existing seam for phone screenshots; no new engine needed. |
| Image input contract | `Frame` (`camera/manager.py:46-57`) | Already carries bytes, size, and timestamp. |
| Vision result contract | `VisionObservation` (`vision/engine.py:40-57`) | Carries description, model, mode, source label, size, summary. |
| Vision routing category | `ModelCategory.VISION` (`interfaces/model.py:28`) | Already used by the existing router and vision engine. |
| Image-capable provider interface | `ModelProvider.chat(images=...)` (`interfaces/model.py:49-62`) | Existing client-level image path, though not router-forwarded. |
| Generic failover/circuit breaker | `models/router.py:230-260`, `:415-459`, `:810-829` | Existing resilience behavior; can be reused as-is. |
| Tool-provider registration pattern | `ToolSpec` / `ToolProvider` | Any future observation tool should follow this pattern. |
| Phone screenshot source | `PhoneTransport.screenshot` (`tools/phone_transport.py:351-376`) | Existing pinned, hidden-display-only PNG capture. |
| Phone observation verification | `PhoneTaskExecutor._observe` (`tools/phone_autonomy.py:542-574`) | Existing before/after hashes and fail-closed observation checks. |

## 6. Missing capabilities

These are `MISSING` today and would have to be added in later phases if Phase 3 proceeds:

1. Screenshot/file/bytes input to `VisionEngine` beyond constructing a `Frame`.
2. PNG handling in the vision path; `_frame_to_data_uri()` hardcodes JPEG.
3. Typed, structured grounding output with coordinates.
4. Object/text/button/icon/region detection or bounding-box emission.
5. Confidence scores.
6. UI element hierarchy with text, accessibility labels, resource IDs, classes,
   bounds, and interactive flags.
7. Screenshot/UI observation correlation token, returned timestamp, and returned
   display dimensions.
8. JSON-mode/structured-output requests through model clients.
9. Vision-specific capability exclusion and fallback.
10. Dedicated vision tests.
11. Enforced `VisionConfig.timeout_seconds` and `keep_frames`.
12. A phone-to-vision bridge; `runtime.py` constructs phone tools and
    `VisionTools` independently.

## 7. Proposed minimum integration points

All items in this section are `PROPOSED`.

1. **Do not modify `VisionEngine` to learn about phones.** Add a narrow adapter
   outside `vision/` that receives a phone screenshot result and constructs a
   `Frame` for `VisionEngine.analyze_frame`.
2. **Convert PNG to JPEG before calling `VisionEngine`.** The existing encoder
   hardcodes `data:image/jpeg;base64,...`; phone screenshots are PNG.
3. **Use `analyze_frame`, not `look`.** `look()` always goes through camera
   acquisition (`engine.py:155-178`, `:188-210`).
4. **Label the source explicitly.** `VisionObservation.camera` is derived from the
   camera device (`engine.py:329`, `:335`); a phone adapter should preserve its
   own source label in a new wrapper rather than misreport a webcam name.
5. **Keep any new tool as an observation first.** Do not add a new action path
   until screenshot/UI grounding and verification are proven.
6. **Do not change `vision.analyze`'s public schema in Phase 3B.** It currently
   accepts only `prompt` with `additionalProperties: False`
   (`tools/vision.py:113-123`). An internal adapter is the smaller seam.
7. **Preserve the existing router.** If a future step needs routing changes, it
   must be a narrowly tested capability/fallback fix, not a second router.

## 8. Recommended data flow

`PROPOSED` high-level flow for later phases:

```text
PhoneTransport.screenshot()
  -> hidden-display PNG + display_id
  -> narrow PNG-to-JPEG Frame adapter
  -> existing VisionEngine.analyze_frame(frame, bounded_prompt)
  -> existing ModelRouter VISION route
  -> free-text or proposed typed grounding result
  -> strict validator
  -> observation bundle (display_id, timestamp, size, candidate, confidence)
  -> PhoneTaskExecutor verification/decision
  -> existing ScopedTools -> ToolRegistry -> PermissionGate -> allowed phone.tap
```

Important: the validator and decision layer are `PROPOSED`; they do not exist
today. The current executor treats screenshot bytes only as a SHA-256 fingerprint
(`phone_autonomy.py:565`, `:816`).

## 9. Security and reliability risks

| Risk | Evidence | Impact |
| --- | --- | --- |
| Stale screenshot | Screenshot timestamp exists only in the filename (`phone_transport.py:366`); `_Observation` has no timestamp (`phone_autonomy.py:251-258`). | A model may describe an older frame than the UI tree used for grounding. |
| Display mismatch | `_observe()` reads display IDs but does not assert screenshot, UI tree, and state agree (`phone_autonomy.py:545-567`). | Grounding could mix observations from different virtual displays after a reconfiguration. |
| No dimensions | `screenshot()` and `ui_tree()` return no width/height; `mAttrs` size text is not parsed (`phone_transport.py:371-413`). | Coordinates cannot be validated against actual display bounds without a new observation field. |
| PNG vs JPEG | Screenshots are PNG (`phone_transport.py:375`); vision encoder hardcodes JPEG (`engine.py:352-356`). | A naive bridge produces an invalid data URI label. |
| Model hallucination | Vision output is free text with no schema, boxes, or confidence (`engine.py:40-57`, `:329-338`). | A model may invent elements or coordinates. |
| Non-vision model selected | `supports(VISION)` is only a score (`router.py:271`); AMI has no VISION hard filter (`routing_intelligence.py:161-173`). | Image call can fail generically or waste a whole failover chain. |
| Secret redaction | Vision content parts are stringified in the adapted chat path (`interfaces/model.py:260-269`, `:212-213`). | Screenshot-derived content needs explicit review before egress. |
| Remote egress | `VisionEngine` routes with `local_only=False` (`engine.py:318-323`). | Screenshots may leave the machine unless an operator chooses local-only routing. |
| CUA confusion | Desktop grounding uses a separate external toolkit (`tools/cua.py:54-68`). | Do not assume desktop boxes apply to the Android display. |
| No tests | No vision tests found. | Regressions in prompt shape, routing, or output parsing would be invisible. |

## 10. Required tests for later phases

These tests are `PROPOSED` and were not run in Phase 3A.

1. PNG screenshot converted to JPEG `Frame` with correct `size` and source label.
2. `VisionEngine.analyze_frame` called with a mocked provider; verify no camera
   `capture_frame` call and no second transport.
3. Router with no vision-capable provider fails with a fixed, safe reason.
4. Router must not select a non-vision provider for an image request once a hard
   capability filter is added.
5. Structured response validator accepts a strict schema and rejects malformed
   JSON, missing fields, out-of-range boxes, multiple ambiguous matches, and low
   confidence.
6. Mismatched display IDs between state, UI tree, and screenshot produce
   `BLOCKED`.
7. Missing dimensions produce `BLOCKED`; coordinates outside dimensions are
   rejected.
8. Sensitive-screen detection still fails closed before any action.
9. `phone.text`, `phone.home`, `phone.key(HOME)`, and `phone.locate` remain
   unavailable to autonomous tasks.
10. Grounded actions still pass through `ScopedTools`, `ToolRegistry`, rules,
    guards, approvals, and redaction.
11. Pause/kill during grounding prevents a subsequent action; resume is explicit.
12. Before/after verification still requires UI or screenshot hash change; ADB
    exit code `0` alone is not proof.
13. Logs and events contain no raw goal, typed text, message content, or raw model
    response beyond approved fixed fields.
14. Regression: `phone.task` still has no natural-language planner rule and
    `phone.locate` remains absent.

## 11. Implementation order summary

Detailed sequencing is in `docs/PHASE_3A_INTEGRATION_PLAN.md`.

| Phase | Focus | Source change posture |
| --- | --- | --- |
| 3B | Observation bridge: screenshot-to-`Frame`, strict result validation, correlation metadata. `PROPOSED`. | No new engine, router, or transport. Observation-only. |
| 3C | Grounding: UI element extraction and deterministic candidate resolution; vision as disambiguation. `PROPOSED`. | Existing tool/provider patterns only. |
| 3D | Bounded action integration: grounded target resolves to existing `phone.tap`/`phone.swipe` arguments through the current gate and verification path. `PROPOSED`. | No expansion of blocked capabilities. |

## 12. Conclusion

`IMPLEMENTED`: Alan already has a usable vision analysis entry point
(`VisionEngine.analyze_frame`), a frame contract (`Frame`), a vision routing
category, generic model failover, hidden-display screenshots, and a fail-closed
autonomous executor with before/after observation hashes.

`MISSING`: Alan does not yet have screenshot ingestion as a public vision tool,
UI-aware structured grounding, boxes/coordinates, confidence, display dimensions,
observation correlation, vision-specific model filtering, or vision tests.

`RECOMMENDED ARCHITECTURE`: add the smallest possible adapter around the existing
`VisionEngine.analyze_frame` and keep all decisions inside the existing
`PhoneTaskExecutor` -> `ScopedTools` -> `ToolRegistry` -> `PermissionGate` path.
Do not create a second vision engine, model router, transport, or executor.
