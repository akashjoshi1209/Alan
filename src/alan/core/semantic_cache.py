"""An in-process response cache for repeated conversation turns.

Layer 7 of the LLM-wrapper checklist. Alan already routes between models; what
it lacked was a way to avoid paying twice for the same question. This cache is
deliberately narrow:

* **Conversation only.** The orchestrator offers a turn to the cache only when
  nothing personal happened in it -- no memory recall, no memory write, no
  tool result, no conversation history, no privacy flag. A cached answer must
  never cross a boundary it was not computed under.
* **Scoped.** The scope string carries the user identity, the local-only
  setting and a hash of the system prompt, so changing the persona or the
  privacy policy cannot serve an answer produced under the old one.
* **Bounded.** An LRU with a TTL: a cache that grows forever is a memory leak
  with extra steps, and a stale answer is worse than a paid one.
* **In memory only.** Nothing is written to disk. The cache is a cost saver,
  not a second, unaudited memory store.

"Matching" is exact after normalisation (case, whitespace) plus an optional
token-Jaccard near-match. There is no embedding model here on purpose: a
semantic match that is wrong costs more than the call it avoided, and the
near-match threshold is conservative.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

_TOKEN = re.compile(r"[a-z0-9']+")
_WS = re.compile(r"\s+")


def normalize_request(text: str) -> str:
    """Case-folded, whitespace-collapsed form used as the exact key."""
    return _WS.sub(" ", (text or "").strip().lower())


def _tokens(text: str) -> frozenset[str]:
    return frozenset(_TOKEN.findall((text or "").lower()))


@dataclass
class _Entry:
    answer: str
    tokens: frozenset[str]
    created: float
    hits: int = 0


@dataclass(frozen=True)
class CacheStats:
    entries: int
    hits: int
    misses: int
    evictions: int
    expired: int


class ResponseCache:
    """A thread-safe LRU with a TTL and an optional near-match lookup."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 600.0,
        max_entries: int = 256,
        min_similarity: float = 0.95,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        # 1.0 means exact-only after normalisation; anything lower enables the
        # token near-match. A threshold below ~0.8 would start serving answers
        # to different questions, so it is clamped.
        self.min_similarity = min(1.0, max(0.8, float(min_similarity)))
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: "OrderedDict[tuple[str, str], _Entry]" = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._expired = 0

    # -- lookup --------------------------------------------------------
    def _live(self, key: tuple[str, str], now: float) -> _Entry | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self.ttl_seconds and now - entry.created > self.ttl_seconds:
            del self._entries[key]
            self._expired += 1
            return None
        return entry

    def get(self, request: str, *, scope: str = "") -> str | None:
        """Return a cached answer for ``request`` within ``scope``, or ``None``."""
        asked = normalize_request(request)
        if not asked:
            return None
        tokens = _tokens(request)
        now = self._clock()
        with self._lock:
            entry = self._live((scope, asked), now)
            if entry is not None:
                entry.hits += 1
                self._entries.move_to_end((scope, asked))
                self._hits += 1
                return entry.answer

            if self.min_similarity < 1.0 and len(tokens) >= 4:
                best_key: tuple[str, str] | None = None
                best_score = 0.0
                for key, candidate in list(self._entries.items()):
                    if key[0] != scope or len(candidate.tokens) < 4:
                        continue
                    if self._live(key, now) is None:
                        continue
                    union = tokens | candidate.tokens
                    if not union:
                        continue
                    score = len(tokens & candidate.tokens) / len(union)
                    if score > best_score:
                        best_score = score
                        best_key = key
                if best_key is not None and best_score >= self.min_similarity:
                    entry = self._entries[best_key]
                    entry.hits += 1
                    self._entries.move_to_end(best_key)
                    self._hits += 1
                    return entry.answer

            self._misses += 1
            return None

    # -- insertion -----------------------------------------------------
    def put(self, request: str, answer: str, *, scope: str = "") -> bool:
        """Store ``answer`` for ``request``. Returns ``False`` if not stored."""
        asked = normalize_request(request)
        if not asked or not answer or not answer.strip():
            return False
        tokens = _tokens(request)
        with self._lock:
            key = (scope, asked)
            if key in self._entries:
                self._entries[key] = _Entry(
                    answer=answer, tokens=tokens, created=self._clock()
                )
                self._entries.move_to_end(key)
                return True
            while len(self._entries) >= self.max_entries:
                self._entries.popitem(last=False)
                self._evictions += 1
            self._entries[key] = _Entry(
                answer=answer, tokens=tokens, created=self._clock()
            )
            return True

    # -- maintenance ---------------------------------------------------
    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> CacheStats:
        with self._lock:
            return CacheStats(
                entries=len(self._entries),
                hits=self._hits,
                misses=self._misses,
                evictions=self._evictions,
                expired=self._expired,
            )

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
