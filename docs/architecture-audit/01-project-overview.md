# Alan — Project Overview

## Application Lifecycle

Alan follows a request-response pipeline where every user input passes through a carefully orchestrated sequence:

1. **Input processing** — Voice (whisper-flow sidecar) or typed `ask` command
2. **Trace capture** — Event bus records all activity for debugging/auditing
3. **Memory retrieval** — Relevant prior lessons and memory items retrieved
4. **Intent/plan generation** — HeuristicPlanner creates a step-by-step plan
5. **Capability selection** — Plan identifies needed capabilities (tools, agents)
6. **Permission gate** — Each capability checked against policy; denial degrades plan
7. **Execution** — Capability runs (tool, agent, LLM call)
8. **Observation** — Result captured, success/failure recorded
9. **Recovery** — If failure, retry with adjusted plan
10. **Memory decision** — Only important observations persist to long-term memory
11. **Response generation** — Model routes and generates final answer

## Major Components

| Component | Location | Description |
|-----------|----------|-------------|
| **CLI** | `src/alan/cli.py` | Typer-based command-line interface |
| **Assistant** | `src/alan/assistant.py` | Stateful chat surface; owns no behavior |
| **Runtime** | `src/alan/runtime.py` | Composition root: builds system from Settings in dependency order |
| **Orchestrator** | `src/alan/core/orchestrator.py` | Single entry point for all requests; implements the pipeline |
| **Planner** | `src/alan/core/planner.py` | HeuristicPlanner creates step-by-step plans from user requests |
| **Permission Gate** | `src/alan/permissions/gate.py` | Never-skips gate; every capability checked before execution |
| **Memory** | `src/alan/memory/providers/` | Multiple backends: json_store, local_store, cognee, mem0 |
| **Model Router** | `src/alan/models/router.py` | LLM provider selection with failover between backends |
| **Tool Registry** | `src/alan/tools/registry.py` | Registered tools: browser, coding, execution, knowledge, music, etc. |
| **Sidecar Architecture** | `src/alan/voice.py`, `src/whisper_recorder.py` | Separate Python environments for voice I/O (whisper-flow, TTS server) |
| **Events** | `src/alan/core/events.py` | JSONL event bus for tracing all activity |

## Technology Stack

- **Python 3.11+** — Primary language
- **Typer** — CLI framework (rich console output)
- **Pydantic** — Settings and data validation (via config.py)
- **SQLite / JSON** — Memory persistence (multiple backends)
- **EventBus** — JSONL-based tracing system
- **MCP** — Potential integration point (mentioned in architecture)
- **Sidecar processes** — Separate Python envs for voice I/O

## Architecture Philosophy

- **Local-first** — All processing on user machine; no API keys required by default
- **Sidecar pattern** — Voice I/O in separate Python environments (ADR-003)
- **Gate-first** — Permission gate never skipped; denial degrades rather than crashes
- **Model-chosen, not assumed** — Router selects LLM, may fail over between backends
- **Memory decided, not dumped** — Only important observations persist; transcript not automatic memory
- **Degrade, don't raise** — Failures return AgentResult with success=False; chat turn must degrade

## Directories Overview

```
src/alan/
├── __main__.py          # Entry point for python -m alan
├── __init__.py          # Package init
├── assistant.py         # Conversational surface
├── cli.py               # CLI entry point
├── config.py            # Settings, paths, environment
├── core/                # Core orchestration
│   ├── events.py        # Event bus
│   ├── orchestrator.py  # Request pipeline
│   ├── planner.py       # Heuristic planner
│   └── scheduler.py     # Task scheduling
├── ecc/                 # ECC catalog and dev tools
├── interfaces/          # Abstract interfaces (model, memory, types, agent_runtime)
├── knowledge/           # Knowledge store and embedder
├── llm/                 # LLM provider integration
├── memory/              # Memory providers (json_store, local_store, cognee, mem0)
├── models/              # Model router
├── permissions/         # Permission gate, rules, queue
├── tools/               # Capability tools (browser, coding, execution, knowledge, music, vibecoder, etc.)
├── sidecars/            # Sidecar management
└── voice.py             # Voice input/output orchestration
```

## Entry Points

- `alan` CLI command (via `src/alan/cli.py` → `typer.Typer`)
- `python -m alan` (via `src/alan/__main__.py`)
- Programmatic: `from alan import Alan; alan = Alan(); result = alan.ask("query")`