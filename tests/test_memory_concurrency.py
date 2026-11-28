"""Concurrency regression tests for LocalMemory SQLite WAL initialization.

Tests that concurrent connection creation, reads, writes, and embedding-worker
flushes do not produce ``database is locked`` errors after the WAL initialization
fix.
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

from alan.interfaces.types import MemoryItem, MemoryLevel, MemoryType
from alan.memory.access import MemoryAccessContext
from alan.memory.providers.local_store import LocalMemory


class _Stats:
    """Thread-safe counters for concurrent test results."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.attempted = 0
        self.succeeded = 0
        self.failed = 0
        self.errors: list[tuple[int, str, str]] = []  # (thread_id, error, tb)

    def attempt(self) -> None:
        with self._lock:
            self.attempted += 1

    def success(self) -> None:
        with self._lock:
            self.succeeded += 1

    def fail(self, thread_id: int, exc: Exception) -> None:
        with self._lock:
            self.failed += 1
            self.errors.append((thread_id, str(exc), traceback.format_exc()))


def _make_item(session_id: str, idx: int, suffix: str = "") -> MemoryItem:
    return MemoryItem(
        content=f"sid={session_id} idx={idx}{suffix}",
        level=MemoryLevel.L2_SESSION,
        type=MemoryType.EPISODE,
        source="test",
        session_id=session_id,
    )


class _WorkerStats:
    """Per-worker results for dedup verification."""

    def __init__(self) -> None:
        self.written_ids: list[str] = []
        self.errors: list[str] = []


def test_concurrent_connection_creation() -> None:
    """Test 1: Ten threads creating connections simultaneously."""
    tmp = tempfile.mkdtemp(prefix="alan-conn-test-")
    stats = _Stats()
    barrier = threading.Barrier(10)

    def worker(tid: int) -> None:
        barrier.wait()
        for _ in range(5):
            stats.attempt()
            try:
                store = LocalMemory(root=tmp)
                conn = store._conn()
                assert conn is not None
                stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                stats.fail(threading.get_ident(), exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(10)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    assert stats.failed == 0, f"Connection creation failures: {stats.errors[:5]}"
    assert stats.succeeded == 50, f"Expected 50 successes, got {stats.succeeded}"
    print(
        f"PASS test_concurrent_connection_creation: "
        f"{stats.succeeded}/{stats.attempted} connections created without errors"
    )


def test_concurrent_writes_unique() -> None:
    """Test 2: Ten threads writing 50 unique records each."""
    tmp = tempfile.mkdtemp(prefix="alan-write-test-")
    store = LocalMemory(root=tmp)
    ctx = MemoryAccessContext(administrative=True)
    stats = _Stats()
    barrier = threading.Barrier(10)

    def worker(tid: int) -> None:
        barrier.wait()
        for i in range(50):
            stats.attempt()
            try:
                item = _make_item(f"t{tid}", i, f"-{threading.get_ident()}")
                store.remember(item, context=ctx)
                stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                stats.fail(threading.get_ident(), exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(10)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    all_items = store.items(context=ctx)
    store.close()

    # Deduplicate by fingerprint+session: same content in same session = 1 row
    unique_items: dict[str, MemoryItem] = {}
    for item in all_items:
        key = (item.session_id, item.content)
        if key not in unique_items:
            unique_items[key] = item

    expected_unique = 10 * 50  # 10 threads × 50 unique items each
    assert stats.failed == 0, f"Write failures: {stats.errors[:5]}"
    assert stats.succeeded == 500, f"Expected 500 successes, got {stats.succeeded}"
    assert len(unique_items) == expected_unique, (
        f"Expected {expected_unique} unique items, got {len(unique_items)}"
    )
    print(
        f"PASS test_concurrent_writes_unique: "
        f"{stats.succeeded}/{stats.attempted} writes, "
        f"{len(unique_items)} unique items persisted"
    )


def test_concurrent_reads_and_writes() -> None:
    """Test 3: Concurrent reads and writes."""
    tmp = tempfile.mkdtemp(prefix="alan-rw-test-")
    store = LocalMemory(root=tmp)
    ctx = MemoryAccessContext(administrative=True)
    write_stats = _Stats()
    read_stats = _Stats()
    barrier = threading.Barrier(4)  # 3 readers + 1 writer
    stop_reading = threading.Event()

    def reader(rid: int) -> None:
        barrier.wait()
        while not stop_reading.is_set():
            read_stats.attempt()
            try:
                store.search("idx", top_k=5, session_id="reader", context=ctx)
                read_stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                read_stats.fail(threading.get_ident(), exc)
            time.sleep(0.001)

    def writer() -> None:
        barrier.wait()
        for i in range(100):
            write_stats.attempt()
            try:
                item = _make_item("rw", i, f"-{threading.get_ident()}")
                store.remember(item, context=ctx)
                write_stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                write_stats.fail(threading.get_ident(), exc)
        stop_reading.set()

    threads = [threading.Thread(target=reader, args=(r,)) for r in range(3)]
    threads.append(threading.Thread(target=writer))
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    store.close()

    assert write_stats.failed == 0, f"Write failures: {write_stats.errors[:5]}"
    assert write_stats.succeeded == 100, (
        f"Expected 100 write successes, got {write_stats.succeeded}"
    )
    assert read_stats.failed == 0, f"Read failures: {read_stats.errors[:5]}"
    print(
        f"PASS test_concurrent_reads_and_writes: "
        f"writes {write_stats.succeeded}/{write_stats.attempted}, "
        f"reads {read_stats.succeeded}/{read_stats.attempted}"
    )


def test_multiple_instances_same_db() -> None:
    """Test 4: Multiple LocalMemory instances sharing one temporary database."""
    tmp = tempfile.mkdtemp(prefix="alan-multi-test-")
    stats = _Stats()
    barrier = threading.Barrier(5)
    ctx = MemoryAccessContext(administrative=True)

    def worker(inst_id: int) -> None:
        barrier.wait()
        store = LocalMemory(root=tmp)  # separate instance, same DB file
        for i in range(20):
            stats.attempt()
            try:
                item = _make_item(f"inst{inst_id}", i, f"-{threading.get_ident()}")
                store.remember(item, context=ctx)
                stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                stats.fail(threading.get_ident(), exc)
        store.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    verify = LocalMemory(root=tmp)
    all_rows = verify.items(context=ctx)
    multi_rows = [
        it for it in all_rows if it.session_id and it.session_id.startswith("inst")
    ]
    verify.close()

    assert stats.failed == 0, f"Multi-instance write failures: {stats.errors[:5]}"
    assert stats.succeeded == 100, f"Expected 100 successes, got {stats.succeeded}"
    assert len(multi_rows) == 100, f"Expected 100 rows, got {len(multi_rows)}"
    print(
        f"PASS test_multiple_instances_same_db: "
        f"{stats.succeeded}/{stats.attempted} writes across 5 instances, "
        f"{len(multi_rows)} rows persisted"
    )


def test_concurrent_writes_and_embedding_worker() -> None:
    """Test 5: Concurrent writes and embedding-worker flushes."""
    tmp = tempfile.mkdtemp(prefix="alan-embed-test-")

    class _FakeEmbedder:
        name = "fake"

        def available(self) -> tuple[bool, str]:
            return True, "fake"

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.1] * 384 for _ in texts]

    store = LocalMemory(root=tmp, embedder=_FakeEmbedder())
    ctx = MemoryAccessContext(administrative=True)
    stats = _Stats()
    barrier = threading.Barrier(2)
    writer_done = threading.Event()

    def writer() -> None:
        barrier.wait()
        for i in range(50):
            stats.attempt()
            try:
                item = _make_item("writer", i, f"-{threading.get_ident()}")
                store.remember(item, context=ctx)
                stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                stats.fail(threading.get_ident(), exc)
        writer_done.set()

    def embedding_worker() -> None:
        barrier.wait()
        writer_done.wait(timeout=30)
        time.sleep(2.0)  # Let the embedding worker flush

    threads = [
        threading.Thread(target=writer),
        threading.Thread(target=embedding_worker),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    all_items = store.items(context=ctx)
    store.close()

    writer_items = [it for it in all_items if it.session_id == "writer"]
    assert stats.failed == 0, f"Write failures: {stats.errors[:5]}"
    assert stats.succeeded == 50, f"Expected 50 successes, got {stats.succeeded}"
    assert len(writer_items) == 50, f"Expected 50 rows, got {len(writer_items)}"
    print(
        f"PASS test_concurrent_writes_and_embedding_worker: "
        f"{stats.succeeded}/{stats.attempted} writes, "
        f"{len(writer_items)} rows persisted"
    )


def test_duplicate_fingerprints_same_instance() -> None:
    """Test 6: Duplicate fingerprint handling - dedup remains unchanged."""
    tmp = tempfile.mkdtemp(prefix="alan-dup-test-")
    store = LocalMemory(root=tmp)
    ctx = MemoryAccessContext(administrative=True)
    stats = _Stats()
    barrier = threading.Barrier(5)

    def worker(tid: int) -> None:
        barrier.wait()
        for i in range(20):
            stats.attempt()
            try:
                # Same content across all threads - dedup should collapse
                item = _make_item("dup-session", i % 10, "-same-content")
                store.remember(item, context=ctx)
                stats.success()
            except Exception as exc:  # noqa: BLE001 - capture for reporting
                stats.fail(threading.get_ident(), exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)

    all_items = store.items(context=ctx)
    dup_items = [it for it in all_items if it.session_id == "dup-session"]
    unique_contents = set(it.content for it in dup_items)
    store.close()

    assert stats.failed == 0, f"Write failures: {stats.errors[:5]}"
    assert stats.succeeded == 100, f"Expected 100 successes, got {stats.succeeded}"
    assert len(unique_contents) == 10, (
        f"Expected 10 unique contents (dedup), got {len(unique_contents)}"
    )
    print(
        f"PASS test_duplicate_fingerprints_same_instance: "
        f"{stats.succeeded}/{stats.attempted} writes, "
        f"{len(unique_contents)} unique contents (dedup working)"
    )


if __name__ == "__main__":
    test_concurrent_connection_creation()
    test_concurrent_writes_unique()
    test_concurrent_reads_and_writes()
    test_multiple_instances_same_db()
    test_concurrent_writes_and_embedding_worker()
    test_duplicate_fingerprints_same_instance()
    print("\nAll concurrency regression tests passed.")
