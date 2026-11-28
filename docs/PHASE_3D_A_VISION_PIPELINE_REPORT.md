# Phase 3D-A — VISION Capability Pipeline Report

Date: 2026-11-22  
Scope: complete explicit `VISION` capability configuration and hard enforcement across every routing path in the existing ALAN architecture.

## Scope and constraints

- The existing uncommitted work was continued in place; no router, engine, model client, provider framework, or external service was introduced.
- No phone changes, device interaction, helper install, permission changes, autonomy enablement, settings-value changes, invented credentials, commits, pushes, or merges were performed.
- `tests/test_core.py` and `tests/test_providers.py` were already modified before this phase and were not edited.
- All automated evidence in this report is mock-only. It proves application-level routing, payload handling, persistence, timeout, and failure-category behavior. It does **not** prove that a real external provider interpreted an image.

## Source changes completed

### Explicit capability declarations

- `src/alan/interfaces/model.py`: `_infer_categories()` no longer infers `VISION` from model names.
- `src/alan/config.py`: added `ProviderSettings.model_capabilities`, `normalize_categories()`, `normalize_model_capabilities()`, `_split_explicit_names()`, and `provider_declarations()`. Comma/pipe/semicolon-separated category strings are split explicitly.
- `config/settings.toml`: comments now state that `categories` and exact-match `model_capabilities` are explicit declarations. No runtime setting values were changed.
- `src/alan/provider_setup.py`: `Candidate` carries explicit `categories` and `model_capabilities`; parsing reads only explicit declarations; `_save()` persists them and preserves arbitrary custom-provider keys except `api_key`; `_CATEGORIES_RE` no longer swallows a following `model_capabilities=` key.

### Tri-state AMI capability model

- `src/alan/models/capability_manager.py`: added `CAPABILITY_STATES`, `MODEL_CAPABILITY_NAMES`, `PROVIDER_CAPABILITY_NAMES`, `validate_capability_overrides()`, `ProviderCapability.vision`, `provider_supports()`, validated override copying, and vision mapping.
- `src/alan/models/ami_state.py`: `AmiState.from_dict()` and `AmiState.to_dict()` validate capability overrides.
- `src/alan/models/provider_registry.py`: provider-level `VISION` is set only from an explicit `vision` category; all other capabilities default to `UNKNOWN`; explicit provenance is recorded.
- `src/alan/models/model_registry.py`: model-level `VISION` is set only from an exact-match `model_capabilities` declaration; no name inference; all other capabilities default to `UNKNOWN`.

### Hard routing enforcement

- `src/alan/models/router.py`:
  - `eligible()` hard-filters `ModelCategory.VISION`.
  - `route()` uses the eligible candidate list and fails closed when none exists.
  - `complete()` and `stream()` re-check prepared and legacy VISION decisions through `_vision_candidate_allowed()`.
  - With AMI projections attached, an unresolved model is `UNKNOWN`, not permission to send an image; prepared decisions cannot bypass VISION gating or fall back to text-only providers.
- `src/alan/models/routing_intelligence.py`: VISION candidates require both provider-level and model-level explicit support; ranked `scored` candidates feed `eligible_candidates` so prepared decisions are consistent with the winner.
- `src/alan/vision/engine.py`: validates frames, sends one structured `image_url` message with `RoutingRequest(category=ModelCategory.VISION, ...)`, bounds the router call with `VisionConfig.timeout_seconds`, and uses fixed failure categories: `unsupported_capability`, `invalid_image`, `timeout`, `provider_failure`, `malformed_response`. Structured phone-grounding prose remains valid; empty/non-string/oversized replies, `data:image/`, and long base64-like runs are rejected.
- `src/alan/tools/vision.py`: passes `settings.vision.timeout` through to `VisionConfig.timeout_seconds`.
- `src/alan/llm/base.py`, `src/alan/llm/cloud.py`, `src/alan/llm/local.py`: structured image content survives redaction; OpenAI and Anthropic preserve image blocks; Ollama translates them into native `images`.

### Live reload consistency

- `src/alan/runtime.py`: added `_build_ami_components()` and `_attach_ami_components()`. `build_runtime()` and `provider_setup.reload_router()` rebuild the router and all AMI projections from one live configuration snapshot, apply validated `AmiState.capability_overrides`, preserve the selection snapshot when available, and rebind runtime, orchestrator, `VisionTools.router`, and `VisionEngine.router`.
- `src/alan/provider_setup.py::reload_router()`: now uses that lifecycle instead of rebuilding only the router.

### Cleanup

- Removed a duplicate `@dataclass` in `src/alan/config.py`, duplicate `TYPE_CHECKING` in `src/alan/models/provider_registry.py`, stale infer-from-model-name comments, and stale `_BUILTIN_CATEGORIES`.
- Corrected the `ProviderSettings.categories` comment that previously claimed empty categories meant “infer from the model name”.

## New isolated test file

`tests/test_phase_3d_a_vision.py` was created with no dependency on edited legacy test files. It covers:

- explicit category/model capability normalization and registry agreement
- model names and image-like names remaining `UNKNOWN`
- override validation and AMI state round-trip
- provider setup parse/save/load of explicit declarations
- VISION requiring both provider-level and exact model-level declarations
- `UNKNOWN` not becoming `SUPPORTED`
- hard filtering in `eligible()`, `route()`, `complete()`, and `stream()`
- prepared VISION decisions with missing model profiles or failed capability checks being rejected
- structured image-payload survival through redaction and OpenAI/Anthropic/Ollama adapters
- invalid image rejection and fixed vision failure categories
- runtime AMI rebuild and `reload_router()` rebinding of router, orchestrator, `VisionTools.router`, and `VisionEngine.router`

## Commands and results

All commands were run from `C:\work\Alan`.

### Syntax checks

```powershell
& .venv\Scripts\python.exe -m compileall -q src/alan
```

Result: no output.

```powershell
& .venv\Scripts\python.exe -m compileall -q src/alan/vision/engine.py src/alan/interfaces/model.py src/alan/llm/base.py src/alan/llm/cloud.py src/alan/llm/local.py src/alan/models/router.py src/alan/models/routing_intelligence.py
```

Result: no output.

### New Phase 3D-A tests

```powershell
& .venv\Scripts\python.exe -m pytest -q tests/test_phase_3d_a_vision.py
```

Result: `26 passed, 3 subtests passed in 0.49s`.

### Phone regression suite

```powershell
& .venv\Scripts\python.exe -m pytest -q tests/tools/test_phone_grounding.py tests/tools/test_phone_transport.py tests/tools/test_phone.py tests/tools/test_phone_autonomy.py
```

Result: `117 passed in 1.37s`.

### Focused provider / router / AMI / vision / phone suite

```powershell
& .venv\Scripts\python.exe -m pytest -q tests/test_phase_3d_a_vision.py tests/test_providers.py tests/test_models.py tests/test_model_management_persistence.py tests/test_router_reliability.py tests/test_router_none_request.py tests/test_ami_phase1.py tests/test_ami_phase2.py tests/tools/test_phone_grounding.py tests/tools/test_phone_transport.py tests/tools/test_phone.py tests/tools/test_phone_autonomy.py
```

Result: `317 passed, 35 subtests passed in 14.29s`.

### Legacy core router check — expected stale expectation

```powershell
& .venv\Scripts\python.exe -m pytest -q tests/test_core.py -k "TestModelRouter"
```

Result: `1 failed, 11 passed, 199 deselected in 0.75s`.

```powershell
& .venv\Scripts\python.exe -m pytest -q tests/test_core.py
```

Result: `1 failed, 210 passed, 103 subtests passed in 7.75s`.

The single failure is `TestModelRouter::test_remote_used_when_local_is_missing_the_capability`. It asserts that a plain `StubModel` with default `GENERAL` categories satisfies `RoutingRequest(category=ModelCategory.VISION)` simply because it is remote. That expectation encodes the pre-3D-A soft-capability behavior and contradicts the explicit-only VISION policy. Per phase constraints, this pre-existing file was not edited. The new isolated suite asserts the required fail-closed behavior instead.

## Safe local configuration inspection

The following read-only inspection was used. It prints only file existence, capability names, booleans, and counts; it never prints credential values.

```powershell
& .venv\Scripts\python.exe -c @'
from pathlib import Path
import json, re, tomllib

root = Path('.')
settings_path = root / 'config' / 'settings.toml'
custom_path = root / 'config' / 'custom_providers.json'
env_path = root / 'config' / '.env'
ami_path = root / 'config' / 'ami_state.json'

print('settings.toml exists:', settings_path.is_file())
if settings_path.is_file():
    with settings_path.open('rb') as fh:
        data = tomllib.load(fh)
    for name in ('openai', 'anthropic', 'groq', 'openrouter', 'ollama'):
        table = data.get(name, {}) if isinstance(data.get(name, {}), dict) else {}
        print('  provider {}: categories={} model_capabilities={}'.format(name, sorted(table.get('categories', [])), sorted((table.get('model_capabilities') or {}).keys())))
    vision = data.get('vision', {}) if isinstance(data.get('vision', {}), dict) else {}
    print('  vision.enabled:', vision.get('enabled', '<default>'))
    print('  vision.timeout_seconds:', vision.get('timeout_seconds', '<default>'))
    print('  vision.prefer_model_set:', bool(str(vision.get('prefer_model', '')).strip()))

print('custom_providers.json exists:', custom_path.is_file())
if custom_path.is_file():
    items = json.loads(custom_path.read_text(encoding='utf-8'))
    print('  provider count:', len(items))
    print('  with categories:', sum(bool(x.get('categories')) for x in items))
    print('  with model_capabilities:', sum(bool(x.get('model_capabilities')) for x in items))
    print('  declaring vision category:', sum('vision' in [str(c).lower() for c in x.get('categories', [])] for x in items))

print('config/.env exists:', env_path.is_file())
if env_path.is_file():
    text = env_path.read_text(encoding='utf-8', errors='replace')
    names = []
    vision_key_nonempty = False
    for line in text.splitlines():
        m = re.match(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=', line)
        if not m:
            continue
        name = m.group(1)
        names.append(name)
        if name == 'VISION_API_KEY':
            vision_key_nonempty = bool(line.split('=', 1)[1].strip())
    vision_names = sorted(n for n in names if n.startswith('VISION'))
    print('  VISION_* names present:', vision_names)
    print('  VISION_API_KEY present:', 'VISION_API_KEY' in names)
    print('  VISION_API_KEY non-empty:', vision_key_nonempty)

print('config/ami_state.json exists:', ami_path.is_file())
if ami_path.is_file():
    state = json.loads(ami_path.read_text(encoding='utf-8'))
    overrides = state.get('capability_overrides', {})
    print('  capability_override count:', len(overrides) if isinstance(overrides, dict) else 'invalid')
'@
```

Result:

```text
settings.toml exists: True
  provider openai: categories=['coding', 'fast', 'general'] model_capabilities=[]
  provider anthropic: categories=['coding', 'fast', 'general'] model_capabilities=[]
  provider groq: categories=['coding', 'fast', 'general'] model_capabilities=[]
  provider openrouter: categories=['coding', 'general', 'reasoning'] model_capabilities=[]
  provider ollama: categories=['fast', 'general'] model_capabilities=[]
  vision.enabled: True
  vision.timeout_seconds: 60.0
  vision.prefer_model_set: False
custom_providers.json exists: True
  provider count: 9
  with categories: 0
  with model_capabilities: 0
  declaring vision category: 0
config/.env exists: True
  VISION_* names present: ['VISION_API_KEY', 'VISION_API_PROTOCOL', 'VISION_BASE_URL', 'VISION_MODEL']
  VISION_API_KEY present: True
  VISION_API_KEY non-empty: True
config/ami_state.json exists: False
```

Interpretation: no current source path establishes an explicitly vision-capable provider or exact-match model capability. The `VISION_*` environment variables belong to the existing external desktop vision-toolkit path and are not consumed by `runtime.build_router()`; their names and presence do not prove capability. A model name containing `vl` must remain `UNKNOWN`.

## Real-provider verification status

Pending. No real image interpretation was performed. There is no configured provider with an explicit `vision` category, no exact-match `model_capabilities` declaration, and no `config/ami_state.json` capability override on this machine. The implementation therefore correctly fails closed for VISION requests under the current live configuration.

Real end-to-end verification remains a separate operator action: declare a verified vision provider and exact model capability using the existing configuration path, then perform a provider call with a real image. Mocked tests cannot establish that result.

## Completion boundary

Phase 3D-A stops here. No commit, push, later-phase work, device action, or unrelated modification was made.
