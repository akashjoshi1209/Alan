"""The memory interface Alan owns.

Every memory backend (the local SQLite store, the cognee sidecar, mem0, the
local JSON store) implements
:class:`MemoryProvider`. Nothing outside ``alan.memory.providers`` may import a
backend library, so the backend stays replaceable (ADR-002).

The seven operations are the brief's contract. Note that *nothing* here decides
what is worth remembering: that judgement belongs to the Memory Agent and the
orchestrator. A provider stores and retrieves; it does not promote.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Sequence

from .types import MemoryItem, MemoryLevel


class MemoryUnavailable(RuntimeError):
    """Raised when a memory backend cannot serve a request.

    Callers treat this as "memory is off", never as a fatal error: a chat turn
    must still succeed when the store is down.
    """


class MemoryProvider(ABC):
    """Persistent, retrievable memory for Alan."""

    name: str = "memory"

    #: Whether ``search`` already filters and orders its own results against
    #: the query (the relevance gate, the session bonus, a vector weight).
    #: Callers that were going to re-apply :func:`alan.memory.relevance.gate`
    #: must skip it for such a backend: re-sorting a blended ordering by the
    #: gate's pure lexical score silently discards everything else the backend
    #: measured. See :meth:`LocalStore.context_block` for that bug worked at
    #: the store level -- this attribute is the switch that keeps it from
    #: being reintroduced by every caller up the line. ``False`` is the safe
    #: default: an unknown provider is still gated before it reaches a prompt.
    applies_relevance_gate: bool = False

    # -- lifecycle -----------------------------------------------------
    def available(self) -> tuple[bool, str]:
        """Return ``(is_available, reason)`` without raising."""
        return True, "ready"

    def close(self) -> None:
        """Release any client or subprocess held by the provider."""
        return None

    # -- write ---------------------------------------------------------
    @abstractmethod
    def remember(self, item: MemoryItem) -> MemoryItem:
        """Store ``item`` and return it as persisted (with its final id)."""

    @abstractmethod
    def update(self, item_id: str, item: MemoryItem) -> bool:
        """Replace an existing item. False when ``item_id`` is unknown."""

    @abstractmethod
    def forget(self, item_id: str | None = None, *, everything: bool = False) -> int:
        """Delete one item, or the whole store when ``everything``.

        Returns the number of items removed.
        """

    # -- read ----------------------------------------------------------
    @abstractmethod
    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        levels: Sequence[MemoryLevel] | None = None,
        min_confidence: float = 0.0,
        session_id: str | None = None,
    ) -> list[MemoryItem]:
        """Semantic search, best match first.

        ``session_id`` is a *ranking hint*, never a filter. Items recorded
        during that session are boosted, so "what tool did we just run?" is
        answered from this conversation; items from other sessions still
        compete on their own merits, because a durable fact about the user is
        just as true now as it was last week. Hard-filtering would make
        persistent memory forget the moment a new chat opened.
        """

    @abstractmethod
    def retrieve(self, item_id: str) -> MemoryItem | None:
        """Fetch one item by id, or ``None``."""

    # -- derived -------------------------------------------------------
    @abstractmethod
    def summarize(self, query: str = "", *, top_k: int = 20) -> str:
        """Condense matching items into a short briefing for a prompt."""

    @abstractmethod
    def promote_to_long_term(self, item: MemoryItem) -> MemoryItem:
        """Move an item to durable scope (L4 user / L5 archive).

        Promotion is an explicit decision by the orchestrator, never a side
        effect of writing.
        """

    # -- listing -------------------------------------------------------
    def items(self) -> Sequence[MemoryItem]:
        """Every stored item, unranked and ungated.

        `search` cannot serve the one workflow that needs the whole store:
        forgetting must *see* what exists, and a relevance-ranked, gated query
        omits exactly the stale items a cleanup exists to remove. A backend
        that cannot enumerate returns an empty sequence rather than guessing --
        `alan forget --list` reporting nothing is recoverable, deleting the
        wrong thing is not.
        """
        return ()

    # -- context helper ------------------------------------------------
    def context_block(
        self,
        query: str,
        *,
        top_k: int = 5,
        max_chars: int = 2000,
        hits: Sequence[MemoryItem] | None = None,
        session_id: str | None = None,
        context: MemoryAccessContext | None = None,
    ) -> str:
        """Search and render as a prompt block. Empty string when no hits.

        Returning ``""`` rather than raising is deliberate: the caller can always
        inject the block, and a dead backend degrades to "no memory" instead of
        breaking the turn.

        ``hits`` lets a caller that has *already* searched pass those results
        in. Without it this method searches again, which doubled the cost of
        every turn against a graph store -- two round trips per question.

        Whatever the backend returns is put through the relevance gate before
        being rendered -- unless the backend declares that it already did
        that (:attr:`applies_relevance_gate`), in which case re-gating would
        only re-sort. A semantic backend is good at choosing candidates and
        was measured returning the same items for unrelated questions, so the
        gate -- not the backend's ordering -- decides what is asserted as
        memory; backends that disagree implement the gate themselves.
        See :mod:`alan.memory.relevance`.
        """
        if hits is None:
            try:
                hits = self.search(query, top_k=top_k, session_id=session_id)
            except TypeError:
                # A provider that predates session-aware search. Losing the
                # ranking hint must never lose the recall itself.
                try:
                    hits = self.search(query, top_k=top_k)
                except Exception:
                    return ""
            except MemoryUnavailable:
                return ""
            except Exception:
                return ""
        if self.applies_relevance_gate:
            return render_block(hits, max_chars=max_chars)
        from ..memory.relevance import gate

        return render_block(gate(query, hits), max_chars=max_chars)


_TOKEN = re.compile(r"[a-z0-9]+")


def _normalized(text: str) -> str:
    """Insensitive to casing, spacing and punctuation: the token stream only.

    Token-based rather than ``.lower().split()`` because "same fact, one has
    a trailing period" is the common case -- the token rule matches what
    :mod:`alan.memory.relevance` considers meaningful anyway.
    """
    return " ".join(_TOKEN.findall(text.lower()))


def render_block(items: Sequence[MemoryItem], *, max_chars: int = 2000) -> str:
    """Render recalled items as a compact, labelled prompt block.

    Duplicate content is rendered once. Episode stores accumulate the same
    fact under every session that touched it, and near-identical hits score
    nearly identically, so without this the block spends most of its budget
    repeating one memory -- the model then cites it five times in one reply
    and the distinct facts that also matched never make it in.
    """
    if not items:
        return ""
    lines: list[str] = []
    seen: set[str] = set()
    used = 0
    for item in items:
        text = item.content.strip()
        if not text:
            continue
        key = _normalized(text)
        if key in seen:
            continue
        seen.add(key)
        line = f"- ({item.level}) {text}"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return ""
    return "Relevant memory:\n" + "\n".join(lines)
