"""OpenManus bridge for Alan.

Delegates complex multi-step tasks (web research, browser automation, sandboxed
Python execution) to OpenManus's ``Manus`` agent running in its own isolated
venv. OpenManus is additive: it never replaces Alan's orchestrator and never
runs unless ``[openmanus] enabled = true``.

Communication protocol
----------------------
This is *not* an MCP integration. The bridge does not speak MCP JSON-RPC and
does not connect to OpenManus's MCP server. Instead, Alan spawns OpenManus's
own venv python as a child process running :mod:`alan.tools.openmanus_bridge`,
passing the task on stdin and reading the agent's final answer from stdout.
OpenManus's ``Manus`` agent performs real NVIDIA inference inside that child
process.

Security principles honoured here:
* Disabled by default — nothing starts until the operator enables it.
* The bridge runs in OpenManus's own venv as a child process of Alan; stopping
  Alan stops it. Alan's process never imports OpenManus code and never sees
  OpenManus's NVIDIA API key (OpenManus's config loads it from its own ``.env``).
* Alan's credential-looking environment variables are stripped before the
  bridge is spawned.
* Every call goes through Alan's permission gate (ceiling, deny rules) before
  the bridge is spawned.
* Results are treated as untrusted data and secrets are redacted before logging.

.. warning:: Filesystem access

    OpenManus's built-in tools (PythonExecute, StrReplaceEditor) run with the
    same host filesystem access as Alan itself. The bridge sets the working
    directory to the configured ``workspace`` (or OpenManus's home), but this
    only limits *relative* paths -- OpenManus tools can still read or write any
    file the user running Alan can access, including Alan's ``.env`` and memory
    database.

    To enforce filesystem isolation, set ``[openmanus] workspace`` to a
    dedicated directory and ensure OpenManus only operates within it. For
    stronger isolation, run OpenManus in a Docker container with restricted
    mounts. Do not enable OpenManus unless you trust its tool use.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from ..config import HOME, OpenManusSettings

logger = logging.getLogger("alan.openmanus")

#: Default location of the OpenManus installation.
DEFAULT_OPENMANUS_HOME = HOME.parent / "OpenManus"

#: The single tool this provider offers. Delegating to OpenManus is one
#: capability (run a task), not a set of file/bash primitives.
TOOL_NAME = "openmanus.run_task"

#: Default request timeout for a single delegated task (seconds).
_REQUEST_TIMEOUT = 60.0


def _redact_str(text: str) -> str:
    out = text
    out = re.sub(r"(?i)(nvapi-[A-Za-z0-9_-]{16,})", "***", out)
    out = re.sub(
        r"(?i)(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{12,})",
        "***",
        out,
    )
    return out


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): ("***" if _looks_secret(str(k)) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _redact_str(value)
    return value


def _looks_secret(key: str) -> bool:
    lowered = key.lower()
    return any(h in lowered for h in ("key", "token", "secret", "password", "api", "credential"))


@dataclass
class OpenManusBridge:
    """A single use of the OpenManus bridge subprocess."""

    python: Path
    bridge_script: Path
    home: str
    workspace: str
    connect_timeout: float
    request_timeout: float

    def run(self, task: str) -> str:
        """Run one task through the Manus agent. Blocks until done."""
        env = os.environ.copy()
        env["OPENMANUS_HOME"] = self.home
        if self.workspace:
            env["OPENMANUS_WORKSPACE"] = self.workspace
        # Safety boundary: block host-side Python execution in OpenManus.
        # OpenManus runs under the same user identity as Alan, so host Python
        # would have unrestricted access to Alan's files, .env, and credentials.
        env["OPENMANUS_DISABLE_HOST_PYTHON"] = "1"
        # Route Python execution through OpenManus's verified Docker sandbox
        # (isolated container, no network, no host mounts, resource limits).
        env["OPENMANUS_USE_DOCKER_SANDBOX"] = "1"
        for key in list(env):
            if _looks_secret(key):
                env.pop(key, None)

        # cwd is scoped to the configured workspace when set, otherwise
        # OpenManus's home. This only limits relative paths -- absolute paths
        # remain accessible to OpenManus tools. See the security warning in
        # this module's docstring.
        cwd = self.workspace or self.home

        proc = subprocess.run(
            [str(self.python), str(self.bridge_script)],
            input=task,
            capture_output=True,
            text=True,
            cwd=cwd,
            env=env,
            timeout=self.request_timeout,
        )
        if proc.returncode != 0:
            err = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            raise RuntimeError(_redact_str(err))
        return proc.stdout.strip()


class OpenManusMCPProvider:
    """ToolProvider offering ``openmanus.run_task``.

    On each call it spawns OpenManus's venv python running the bridge script,
    which creates a :class:`app.agent.manus.Manus` agent and runs the task
    through real NVIDIA inference. One bridge per call keeps state isolated and
    avoids hung connections; the startup cost is acceptable for research and
    browser tasks that run for tens of seconds anyway.
    """

    name = "openmanus"

    def __init__(self, settings: OpenManusSettings) -> None:
        self.settings = settings
        home = settings.home or str(DEFAULT_OPENMANUS_HOME)
        self.home = home
        self.workspace = settings.workspace
        self.python = Path(home) / ".venv" / "Scripts" / "python.exe"
        if not self.python.exists():
            # Fall back to the current interpreter if the venv python is absent.
            import sys

            self.python = Path(sys.executable)
        self.bridge_script = Path(__file__).with_name("openmanus_bridge.py")
        self._lock = threading.Lock()
        self._checked = False
        self._available = False

    # -- ToolProvider surface -------------------------------------------

    def available(self) -> tuple[bool, str]:
        if not self.settings.enabled:
            return False, "disabled"
        with self._lock:
            if not self._checked:
                self._checked = True
                self._available = self.python.exists() and self.bridge_script.exists()
            if not self._available:
                return False, f"bridge not found (python={self.python})"
        return True, "ready"

    def tools(self) -> Sequence[Any]:
        from ..interfaces.types import RiskLevel, ToolSpec

        if not self.settings.enabled:
            return ()
        ceiling = self._ceiling()
        spec = ToolSpec(
            name=TOOL_NAME,
            description=(
                "Delegate a complex multi-step task to OpenManus (web research, "
                "browser automation, sandboxed Python). Pass the full task as "
                "`task`. Returns the agent's final answer."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "The task for OpenManus to carry out.",
                    }
                },
                "required": ["task"],
                "additionalProperties": False,
            },
            output_schema={"type": "object"},
            risk=ceiling,
            permissions=("openmanus.run_task",),
            timeout=self.settings.request_timeout,
            executor=self._make_executor(),
            tags=("openmanus", "delegate"),
        )
        return (spec,)

    def close(self) -> None:
        """Nothing persistent to release; each call spawns its own process."""
        return None

    # -- internal -------------------------------------------------------

    def _ceiling(self) -> Any:
        from ..interfaces.types import RiskLevel

        try:
            return RiskLevel[self.settings.ceiling.upper()]
        except (KeyError, AttributeError):
            return RiskLevel.LOW_RISK

    def _make_executor(self) -> Callable[..., Any]:
        def _execute(task: str = "", **kwargs: Any) -> str:
            # The bridge reads the task from stdin; accept it as `task` or as
            # the single positional argument.
            if not task and kwargs:
                task = kwargs.get("task", "")
            if not isinstance(task, str) or not task.strip():
                return "error: openmanus.run_task requires a non-empty `task`"

            bridge = OpenManusBridge(
                python=self.python,
                bridge_script=self.bridge_script,
                home=self.home,
                workspace=self.workspace,
                connect_timeout=self.settings.connect_timeout,
                request_timeout=self.settings.request_timeout,
            )
            try:
                result = bridge.run(task)
            except TimeoutError as exc:
                return f"error: OpenManus task timed out after {self.settings.request_timeout}s"
            except Exception as exc:  # noqa: BLE001
                return f"error: {_redact_str(f'OpenManus bridge error: {exc}')}"
            return _redact(result)

        return _execute
