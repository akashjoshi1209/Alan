"""Proactive suggestions for Alan.

A small, honest proactive layer: it does not act on its own. It assembles a
briefing from memory, schedule and pending approvals, and hands it to the
caller (CLI, chat or scheduler) to display or send. Nothing here touches the
machine; it only reads.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .config import load_settings


def morning_brief(alan: Any) -> str:
    """Build a short morning briefing from Alan's current state."""
    lines: list[str] = []
    lines.append(f"Morning brief - {datetime.now().strftime('%A %Y-%m-%d %H:%M')}")
    lines.append("")

    # Memory recall
    try:
        if getattr(alan, "memory", None) is not None:
            hits = alan.memory.search("priorities tasks reminders", top_k=5, session_id=getattr(alan, "session_id", None))
            if hits:
                lines.append("Remembered:")
                for h in hits[:5]:
                    lines.append(f"  - {h.content.strip()[:120]}")
                lines.append("")
    except Exception:  # noqa: BLE001 - briefing must never crash
        pass

    # Scheduled tasks
    try:
        sched = getattr(alan, "scheduler", None)
        if sched is not None:
            tasks = list(sched.store.list()) if hasattr(sched, "store") else []
            pending = [t for t in tasks if getattr(t, "status", "") in ("pending", "scheduled", "waiting_approval")]
            if pending:
                lines.append(f"Scheduled ({len(pending)}):")
                for t in pending[:8]:
                    lines.append(f"  - {getattr(t, 'request', str(t))[:120]}")
                lines.append("")
    except Exception:  # noqa: BLE001
        pass

    # Pending approvals
    try:
        approvals = getattr(alan, "pending_approvals", None)
        if callable(approvals):
            items = approvals() or []
            if items:
                lines.append(f"Approvals waiting ({len(items)}):")
                for a in items[:8]:
                    lines.append(f"  - {str(a)[:120]}")
                lines.append("")
    except Exception:  # noqa: BLE001
        pass

    if len(lines) <= 3:
        lines.append("Nothing pending. Have a good day.")

    lines.append("")
    lines.append("Reply with a task, or /schedule add ... to plan one.")
    return "\n".join(lines)


def proactive_enabled() -> bool:
    try:
        settings = load_settings()
        return bool(getattr(settings, "proactive", None) and getattr(settings.proactive, "enabled", False))
    except Exception:  # noqa: BLE001
        return False
