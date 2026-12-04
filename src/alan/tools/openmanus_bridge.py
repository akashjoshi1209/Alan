"""One-shot bridge: run a single task through OpenManus's Manus agent.

Spawned by :class:`OpenManusMCPProvider` using OpenManus's own venv python
with ``cwd`` set to the OpenManus home. Reads the task from stdin, prints the
agent's final answer to stdout, and exits.

This module never imports Alan code and never sees Alan's credentials. The
NVIDIA API key is loaded by OpenManus's own config from OpenManus's ``.env``.
Browser Use is disabled here (it needs `uvx` and an isolated Chromium); the
 Manus agent still runs with PythonExecute, StrReplaceEditor and AskHuman,
 which covers research and sandboxed Python execution.
"""

from __future__ import annotations

import asyncio
import os
import sys

# Make OpenManus importable. The caller sets OPENMANUS_HOME to the OpenManus
# directory and launches this script with OpenManus's venv python.
_HOME = os.environ.get("OPENMANUS_HOME", "")
if _HOME and _HOME not in sys.path:
    sys.path.insert(0, _HOME)

# Keep the bridge focused and reliable: Browser Use needs `uvx` plus a
# Chromium profile. Manus degrades gracefully without it.
os.environ.setdefault("OPENMANUS_DISABLE_BROWSER_USE", "1")


async def _run(task: str) -> str:
    from app.agent.manus import Manus

    manus = await Manus.create()
    try:
        return await manus.run(task)
    finally:
        await manus.cleanup()


def main() -> None:
    task = sys.stdin.read()
    if not task or not task.strip():
        print("error: empty task", file=sys.stderr)
        sys.exit(2)
    try:
        result = asyncio.run(_run(task))
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - report, never crash the bridge
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    print(result)


if __name__ == "__main__":
    main()
