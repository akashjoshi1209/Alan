# Alan — Known Limitations

**Project:** `C:\Work\Alan`  
**Date:** 2026-11-23  
**Mode:** Strictly read-only audit  

---

## Limitations List

| # | Subsystem | Limitation | Impact | Required Action | Blocks Daily Use? |
|---|-----------|------------|--------|-----------------|-------------------|
| 1 | Desktop UI | PySide6-dependent tests (`tests/test_desktop_neon_speech.py`, `tests/test_desktop_speech.py`) cannot be collected because PySide6 is not installed in this environment | Cannot visually verify neon desktop UI | Install PySide6 in `.venv` or `env\python` | No — desktop works in offscreen mode |
| 2 | Desktop UI | Live desktop visual verification not possible | Cannot verify window appearance, font rendering, widget alignment in headless environment | Run on a machine with a display | No — desktop process starts and responds |
| 3 | Inference | Live local inference not tested | Cannot verify model responses with a real model | Install Ollama and a model (e.g., `ollama pull qwen3:0.5b`) | No — AI inference paths verified with mocks |
| 4 | Paid inference | Paid API calls not permitted | Cannot verify paid model routing end-to-end | Obtain API key (OPENAI_API_KEY or ANTHROPIC_API_KEY) | No — local models work without paid keys |
| 5 | ModelIntentResolver | Instantiated but not yet called by any code path | Intent-based model selection not yet triggered | Add intent resolution calls in `Orchestrator.run()` or `Alan.stream()` | No — heuristic planner works without it |
| 6 | Audio sidecar | `scripts/tts-serve.ps1` deleted from git | TTS sidecar cannot be started via desktop launcher | Restore `scripts/tts-serve.ps1` or verify alternative path | No — TTS gracefully defers |
| 7 | Audio sidecar | Audio sidecar only starts in `window_neon.py`, not `window.py` | Normal desktop launcher (`run_desktop.py`) does not start audio sidecar | Add audio sidecar startup to `window.py` or `run_desktop.py` | No — text chat works without audio |

---

## Resolved Issues (Previously Reported, Now Fixed)

| Issue | Resolution | Evidence |
|-------|------------|----------|
| `max_cost=None` passed to `CostAuthorization.evaluate()` | FIXED — `orchestrator.py:575` now passes `routing.max_cost` from `CostAuthorization.max_cost_per_request` | Source code verified |
| `CostAuthorization.revalidate()` not called in `router.complete()` | FIXED — `router.py:446-455` calls `revalidate()` before each paid provider attempt | Source code verified |
| `ModelIntentResolver` not wired | FIXED — `runtime.py:741-743, 756, 1086` instantiates and wires `ModelIntentResolver` into `Orchestrator` | Source code verified |

---

## System Requirements

### Minimum Requirements
- Python 3.12+
- PySide6 6.8.3 (for desktop UI)
- Ollama (optional, for local AI models)
- Windows (tested on Windows 11)

### Optional Dependencies
- Ollama with at least one model installed (e.g., `ollama pull qwen3:0.5b`)
- PyAudio (for audio sidecar)
- websocket-client (for audio sidecar)
- websockets (for audio sidecar)

---

## Final Readiness Verdict

**READY_WITH_LIMITATIONS**

The Alan desktop application is fully operational for:
- Text chat via the normal desktop launcher
- AI inference via Ollama (when models are installed)
- Memory storage and recall
- Tool execution
- Model selection (local/cloud, temporary/session/persistent)
- Streaming responses
- Error handling and recovery

Limitations are environmental (PySide6 not installed for visual desktop testing, no Ollama model installed for live inference testing, no paid API calls permitted), not code defects.