"""Multica integration for Alan.

Integrates multica-ai/multica (github.com/multica-ai/multica) as an agent
management layer inside Alan. Multica provides:

* A CLI for managing AI coding agents as teammates
* An agent daemon that executes tasks locally
* Skill bundles that agents can reuse
* Workspaces, issues, and progress tracking

This module wraps the ``multica`` CLI so Alan can:

* List available multica agents and skills
* Delegate tasks to multica-managed agents
* Track task progress and results
* Combine multica agents with Alan's own ECC skills, vibecoder, and cua tools

Nothing here requires the multica server to be running. The CLI works
standalone for basic operations; the full daemon/server (Docker required)
adds persistent sessions, issue tracking, and multi-agent coordination.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec

#: Where the multica CLI lives. Check PATH first, then common install locations.
_MULTICA_CLI_CANDIDATES = [
    os.environ.get("MULTICA_CLI", ""),
    "multica",
    str(Path.home() / ".multica" / "bin" / "multica.exe"),
    str(Path.home() / ".multica" / "bin" / "multica"),
    str(Path.home() / ".local" / "bin" / "multica"),
]


def _find_multica_cli() -> str:
    """Find the multica CLI executable, checking PATH and common install locations."""
    for candidate in _MULTICA_CLI_CANDIDATES:
        if not candidate:
            continue
        try:
            result = subprocess.run(
                [candidate, "version"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if result.returncode == 0:
                return candidate
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return "multica"  # fallback, will fail with a clear error


#: Where multica stores its config and data.
MULTICA_HOME = Path.home() / ".multica"


def _run_multica(args: Sequence[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    """Run a multica CLI command and return the completed process."""
    exe = _find_multica_cli()
    cmd = [exe, *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "NO_COLOR": "1"},
    )


def multica_available() -> tuple[bool, str]:
    """Check if the multica CLI is installed and usable."""
    try:
        result = _run_multica(["version"], timeout=10.0)
        if result.returncode == 0:
            # Parse version from output like "multica 0.8.2 (commit: ...)"
            version_line = result.stdout.strip().splitlines()[0] if result.stdout else ""
            return True, version_line
        return False, f"multica CLI returned exit code {result.returncode}"
    except FileNotFoundError:
        return False, "multica CLI not found. Install with: irm https://raw.githubusercontent.com/multica-ai/multica/main/scripts/install.ps1 | iex"
    except subprocess.TimeoutExpired:
        return False, "multica CLI timed out"
    except Exception as exc:  # noqa: BLE001
        return False, f"multica CLI error: {exc}"


@dataclass
class MulticaAgent:
    """One multica-managed agent."""

    name: str
    provider: str
    status: str
    capabilities: list[str] = field(default_factory=list)
    current_task: str | None = None


@dataclass
class MulticaTask:
    """One task delegated to a multica agent."""

    task_id: str
    title: str
    description: str
    status: str
    agent: str | None = None
    result: str | None = None
    created_at: str | None = None


class MulticaTools(ToolProvider):
    """Multica agent management tools for Alan.

    Wraps the multica CLI so Alan can delegate tasks to multica-managed
    agents, list available agents and skills, and track task progress.

    All tools are read-only or delegation-only: they never modify Alan's
    own codebase unless explicitly asked.
    """

    name = "multica"

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled

    def available(self) -> tuple[bool, str]:
        if not self._enabled:
            return False, "disabled in settings"
        return multica_available()

    def close(self) -> None:
        return None

    def tools(self) -> Sequence[ToolSpec]:
        specs: list[ToolSpec] = [
            ToolSpec(
                name="multica.status",
                description="Check multica CLI status and configuration.",
                input_schema={"type": "object", "properties": {}, "required": []},
                output_schema={"type": "object"},
                risk=RiskLevel.SAFE,
                permissions=("multica.observe",),
                timeout=10.0,
                executor=self._status,
                tags=("multica", "observe", "status"),
            ),
            ToolSpec(
                name="multica.list_agents",
                description="List all multica-managed agents and their status.",
                input_schema={"type": "object", "properties": {}, "required": []},
                output_schema={"type": "array"},
                risk=RiskLevel.SAFE,
                permissions=("multica.observe",),
                timeout=10.0,
                executor=self._list_agents,
                tags=("multica", "observe", "agents"),
            ),
            ToolSpec(
                name="multica.list_skills",
                description="List all multica skill bundles available to agents.",
                input_schema={"type": "object", "properties": {}, "required": []},
                output_schema={"type": "array"},
                risk=RiskLevel.SAFE,
                permissions=("multica.observe",),
                timeout=10.0,
                executor=self._list_skills,
                tags=("multica", "observe", "skills"),
            ),
            ToolSpec(
                name="multica.delegate",
                description="Delegate a task to a multica-managed agent. The agent will work on it autonomously and report back.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "description": "Task description for the agent"},
                        "agent": {"type": "string", "description": "Specific agent name (optional, lets multica choose)"},
                        "skills": {"type": "array", "items": {"type": "string"}, "description": "Skills to use for this task"},
                    },
                    "required": ["task"],
                },
                output_schema={"type": "object"},
                risk=RiskLevel.MEDIUM_RISK,
                permissions=("multica.act",),
                timeout=300.0,
                executor=self._delegate,
                tags=("multica", "act", "delegate"),
            ),
        ]
        return tuple(specs)

    # -- executors ---------------------------------------------------------

    def _status(self) -> dict[str, Any]:
        available, reason = multica_available()
        result: dict[str, Any] = {
            "ok": available,
            "available": available,
            "reason": reason,
        }
        if available:
            try:
                result_proc = _run_multica(["auth", "status"], timeout=10.0)
                if result_proc.returncode == 0:
                    result["auth"] = result_proc.stdout.strip()
            except Exception:  # noqa: BLE001
                result["auth"] = "unknown"
        return result

    def _list_agents(self) -> dict[str, Any]:
        available, _ = multica_available()
        if not available:
            return {
                "ok": False,
                "error": "multica CLI not available. Install with: irm https://raw.githubusercontent.com/multica-ai/multica/main/scripts/install.ps1 | iex",
            }
        try:
            result = _run_multica(["agent", "list"], timeout=15.0)
            if result.returncode != 0:
                return {
                    "ok": False,
                    "error": f"multica agent list failed: {result.stderr.strip()}",
                }
            # Parse multica agent list output (format depends on version)
            agents: list[dict[str, Any]] = []
            for line in result.stdout.strip().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split("|")]
                if len(parts) >= 2:
                    agents.append({
                        "name": parts[0],
                        "provider": parts[1] if len(parts) > 1 else "unknown",
                        "status": parts[2] if len(parts) > 2 else "unknown",
                    })
            return {"ok": True, "agents": agents, "count": len(agents)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"failed to list agents: {exc}"}

    def _list_skills(self) -> dict[str, Any]:
        available, _ = multica_available()
        if not available:
            return {
                "ok": False,
                "error": "multica CLI not available",
            }
        try:
            result = _run_multica(["skill", "list"], timeout=15.0)
            if result.returncode != 0:
                return {
                    "ok": False,
                    "error": f"multica skill list failed: {result.stderr.strip()}",
                }
            skills: list[dict[str, Any]] = []
            for line in result.stdout.strip().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [p.strip() for p in line.split("|")]
                if len(parts) >= 2:
                    skills.append({
                        "name": parts[0],
                        "description": parts[1] if len(parts) > 1 else "",
                    })
            return {"ok": True, "skills": skills, "count": len(skills)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"failed to list skills: {exc}"}

    def _delegate(
        self,
        task: str,
        agent: str | None = None,
        skills: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        available, _ = multica_available()
        if not available:
            return {
                "ok": False,
                "error": "multica CLI not available",
            }
        argv = ["agent", "delegate", "--task", task]
        if agent:
            argv += ["--agent", agent]
        if skills:
            argv += ["--skills", ",".join(skills)]
        try:
            result = _run_multica(argv, timeout=300.0)
            if result.returncode != 0:
                return {
                    "ok": False,
                    "error": f"multica delegate failed: {result.stderr.strip()}",
                }
            # Parse delegation result
            output = result.stdout.strip()
            return {
                "ok": True,
                "task": task,
                "result": output,
                "agent": agent,
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": "multica delegate timed out after 300 seconds",
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"delegate failed: {exc}"}

