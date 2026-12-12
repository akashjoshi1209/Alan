"""Layer 7 response cache: scoping, TTL, LRU and conservative fuzzy matching."""

from __future__ import annotations

import unittest

from alan.core.semantic_cache import ResponseCache, normalize_request


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class NormalizeTest(unittest.TestCase):
    def test_case_and_whitespace_are_normalised(self):
        self.assertEqual(normalize_request("  Hello   World \n"), "hello world")

    def test_empty(self):
        self.assertEqual(normalize_request(""), "")


class ResponseCacheTest(unittest.TestCase):
    def test_exact_hit_is_case_and_space_insensitive(self):
        cache = ResponseCache()
        self.assertTrue(cache.put("What is 2+2?", "4"))
        self.assertEqual(cache.get("  what IS   2+2? "), "4")
        self.assertEqual(cache.stats().hits, 1)

    def test_scope_isolation(self):
        cache = ResponseCache()
        cache.put("hello there", "answer", scope="alice")
        self.assertIsNone(cache.get("hello there", scope="bob"))
        self.assertEqual(cache.get("hello there", scope="alice"), "answer")

    def test_empty_requests_and_answers_are_not_stored(self):
        cache = ResponseCache()
        self.assertFalse(cache.put("", "answer"))
        self.assertFalse(cache.put("question", "   "))
        self.assertIsNone(cache.get(""))
        self.assertEqual(len(cache), 0)

    def test_ttl_expiry(self):
        clock = _Clock()
        cache = ResponseCache(ttl_seconds=10, clock=clock)
        cache.put("question one", "answer")
        clock.advance(11)
        self.assertIsNone(cache.get("question one"))
        stats = cache.stats()
        self.assertEqual(stats.expired, 1)
        self.assertEqual(stats.entries, 0)

    def test_put_refreshes_an_existing_entry(self):
        clock = _Clock()
        cache = ResponseCache(ttl_seconds=10, clock=clock)
        cache.put("question", "old")
        clock.advance(9)
        cache.put("question", "new")
        clock.advance(9)
        self.assertEqual(cache.get("question"), "new")
        self.assertEqual(len(cache), 1)

    def test_lru_eviction(self):
        cache = ResponseCache(max_entries=2)
        cache.put("first", "1")
        cache.put("second", "2")
        self.assertEqual(cache.get("first"), "1")  # first is now most recent
        cache.put("third", "3")
        self.assertIsNone(cache.get("second"))
        self.assertEqual(cache.get("first"), "1")
        self.assertEqual(cache.stats().evictions, 1)

    def test_near_match_on_reordered_tokens(self):
        cache = ResponseCache(min_similarity=0.95)
        cache.put("train local model safely with data", "answer")
        # Same token set, different order: Jaccard similarity is 1.0.
        self.assertEqual(
            cache.get("data with safely model local train"), "answer"
        )

    def test_exact_only_threshold_disables_fuzzy_matching(self):
        cache = ResponseCache(min_similarity=1.0)
        cache.put("train local model safely with data", "answer")
        self.assertIsNone(cache.get("data with safely model local train"))
        self.assertEqual(cache.stats().misses, 1)

    def test_short_requests_never_match_fuzzily(self):
        cache = ResponseCache(min_similarity=0.9)
        cache.put("local model run", "answer")
        self.assertIsNone(cache.get("run model local"))

    def test_fuzzy_lookup_stays_inside_the_scope(self):
        cache = ResponseCache(min_similarity=0.95)
        cache.put("train local model safely with data", "answer", scope="alice")
        self.assertIsNone(
            cache.get("data with safely model local train", scope="bob")
        )

    def test_threshold_is_clamped_to_the_safe_range(self):
        self.assertEqual(ResponseCache(min_similarity=0.1).min_similarity, 0.8)
        self.assertEqual(ResponseCache(min_similarity=2.0).min_similarity, 1.0)

    def test_clear_empties_entries(self):
        cache = ResponseCache()
        cache.put("question", "answer")
        cache.clear()
        self.assertEqual(len(cache), 0)


if __name__ == "__main__":
    unittest.main()
