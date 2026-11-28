import sys

path = r"C:\work\Alan\src\alan\assistant.py"
with open(path, 'r', encoding='utf-8') as f:
    text = f.read()

old = r'''class StreamConsumer:
    """Consumer-facing iterator for stream().

    Reads tokens from a bounded queue produced by a generation worker and
    yields them to the caller.  Does NOT own turn ownership -- the worker
    owns it and releases it in close().

    Implements the iterator protocol (__iter__, __next__) and close() so that
    ownership is released deterministically whether or not next() was ever
    called.
    """

    def __init__(
        self,
        alan: "Alan",
        text: str,
        remember: bool,
        session_id: str,
        cancel: threading.Event,
        token_queue: "queue.Queue[object]",
        worker_done: threading.Event,
        orchestrator: Any,
        watchdog: threading.Timer,
        watchdog_timeout: float,
        watchdog_callback: Callable[[], None],
    ) -> None:
        self._alan = alan
        self._text = text
        self._remember = remember
        self._session_id = session_id
        self._cancel = cancel
        self._token_queue = token_queue
        self._worker_done = worker_done
        self._orchestrator = orchestrator
        self._watchdog = watchdog
        self._watchdog_timeout = watchdog_timeout
        self._watchdog_callback = watchdog_callback
        self._parts: list[str] = []
        self._completed = False
        self._cancelled = False
        self._closed = False
        self._turn_released = False
        self._cleanup_error: Exception | None = None
        # Guard for concurrent next()/close() calls from multiple threads.
        # Serializes turn ownership release so it happens exactly once.
        self._lifecycle_lock = threading.Lock()
        # Guard for __next__() to prevent concurrent iteration.
        self._iteration_lock = threading.Lock()
        # Guard for _next_in_progress to prevent watchdog cancellation while
        # next() is blocked waiting for a chunk from the provider.
        self._next_in_progress = False

    def __repr__(self) -> str:
        return f"<StreamConsumer text={self._text!r} closed={self._closed}>"

    def __iter__(self) -> "StreamConsumer":
        return self

    def __next__(self) -> str:
        with self._lifecycle_lock:
            if self._closed:
                raise StopIteration

        while True:
            try:
                # Mark that next() is actively waiting for a chunk.  This
                # prevents the watchdog from firing while we are blocked in
                # queue.get(), waiting for the provider to produce the next
                # chunk.  Only a genuinely abandoned consumer (not calling
                # next() at all) should trigger the watchdog.
                with self._lifecycle_lock:
                    self._next_in_progress = True
                try:
                    item = self._token_queue.get(timeout=0.1)
                finally:
                    with self._lifecycle_lock:
                        self._next_in_progress = False
            except queue.Empty:
                if self._worker_done.is_set() and self._token_queue.empty():
                    raise StopIteration
                continue

            # Reset watchdog on every successful read -- slow consumers that
            # keep reading are not abandoned.  Only consumers that stop calling
            # next() entirely will trigger the watchdog.
            self._watchdog.cancel()
            self._watchdog = threading.Timer(self._watchdog_timeout, self._watchdog_callback)
            self._watchdog.daemon = True
            self._watchdog.start()

            if isinstance(item, BaseException):
                # Worker encountered an exception.
                self._alan._set_turn_state("failed")
                self._cancel.set()
                self._finalize(completed=False, cancelled=True)
                raise item

            if item is _STREAM_END:
                self._completed = True
                self._alan._set_turn_state("completed")
                self._finalize(completed=True, cancelled=False)
                raise StopIteration

            if self._cancel.is_set():
                # Cancellation requested (watchdog or consumer).
                self._cancelled = True
                self._alan._set_turn_state("cancellation_requested")
                self._finalize(completed=False, cancelled=True)
                raise StopIteration

            self._parts.append(item)
            return item

    def close(self) -> None:
        """Signal cancellation, wait for worker termination, release ownership.

        Must be called when the consumer is done with the stream, whether or
        not next() was ever called.  Safe to call multiple times.

        Turn ownership is released ONLY after the generation worker has
        confirmed termination via worker_done.  If the wait times out, ownership
        is NOT released -- the turn remains owned to prevent another turn from
        starting while the worker is still active.  Subsequent calls to close()
        will retry releasing ownership once the worker has terminated.
        """
        with self._lifecycle_lock:
            if self._turn_released:
                return
            if not self._closed:
                self._closed = True
                self._watchdog.cancel()
                self._alan._set_turn_state("terminated")
                self._cancel.set()

        # Wait for the worker to terminate before releasing ownership.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if worker_terminated:
            # Worker completed within timeout -- release ownership now.
            with self._lifecycle_lock:
                if self._turn_released:
                    return
                self._turn_released = True
            with self._alan._turn_cond:
                self._alan._turn_deadline = None
                self._alan._turn_cancel = None
            self._alan._release_turn()
            return

        # Worker did not terminate within 30 seconds.  Start a daemon thread
        # that will wait indefinitely for the worker and release ownership
        # when it finally terminates.  This guarantees ownership is released
        # even if the consumer never calls close() again after the timeout.
        release_thread = threading.Thread(
            target=consumer._release_on_worker_done, daemon=True, name="stream-cleanup"
        )
        release_thread.start()
        self._alan._set_turn_state("termination_timeout")

    def _release_on_worker_done(self) -> None:
        """Wait for worker termination and release turn ownership.

        Called as a daemon thread from close() when the initial 30-second wait
        times out.  Ensures ownership is released even if the consumer never
        calls close() again after the timeout.
        """
        self._worker_done.wait()  # Wait indefinitely -- no timeout
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        with self._alan._turn_cond:
            self._alan._turn_deadline = None
            self._alan._turn_cancel = None
        self._alan._release_turn()
    def __del__(self) -> None:
        """Best-effort cleanup if close() was not called."""
        try:
            self.close()
        except Exception:  # noqa: BLE001 - best effort in destructor
            pass

    def _finalize(self, completed: bool, cancelled: bool) -> None:
        """Record the turn atomically under lock.

        Only successful completion (not interrupted by cancellation,
        exception, or consumer close) writes to history and memory.
        Always releases turn ownership after the worker has terminated.
        """
        if completed and not cancelled:
            with self._alan._lock:
                reply = "".join(self._parts)
                self._alan._remember(self._text, reply)
                try:
                    writes = self._orchestrator.store_turn(
                        self._text, reply, session_id=self._session_id,
                        remember=self._remember,
                    )
                except Exception:
                    writes = []
                self._alan._store_memory(writes)

        # Ensure the generation worker has terminated before releasing
        # turn ownership.  This guarantees the provider iterator has been
        # closed and no background thread is still running for this turn.
        # If the wait times out, start a daemon thread that will wait
        # indefinitely and release ownership when the worker eventually
        # terminates -- even if the consumer never calls close() again.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if not worker_terminated:
            self._alan._set_turn_state("termination_timeout")
            threading.Thread(
                target=consumer._release_on_worker_done, daemon=True,
                name="stream-cleanup-finalize"
            ).start()
            return
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        self._alan._release_turn()'''

new = r'''class StreamConsumer:
    """Consumer-facing iterator for stream().

    Reads tokens from a bounded queue produced by a generation worker and
    yields them to the caller.  Does NOT own turn ownership -- the worker
    owns it and releases it in close().

    Implements the iterator protocol (__iter__, __next__) and close() so that
    ownership is released deterministically whether or not next() was ever
    called.
    """

    def __init__(
        self,
        alan: "Alan",
        text: str,
        remember: bool,
        session_id: str,
        cancel: threading.Event,
        token_queue: "queue.Queue[object]",
        worker_done: threading.Event,
        orchestrator: Any,
        watchdog_timeout: float,
    ) -> None:
        self._alan = alan
        self._text = text
        self._remember = remember
        self._session_id = session_id
        self._cancel = cancel
        self._token_queue = token_queue
        self._worker_done = worker_done
        self._orchestrator = orchestrator
        self._watchdog: threading.Timer | None = None
        self._watchdog_timeout = watchdog_timeout
        self._watchdog_callback: Callable[[int], None] | None = None
        self._watchdog_generation = 0
        self._watchdog_retired = False
        self._parts: list[str] = []
        self._completed = False
        self._cancelled = False
        self._closed = False
        self._turn_released = False
        self._cleanup_error: Exception | None = None
        # Guard for concurrent next()/close() calls from multiple threads.
        # Serializes turn ownership release so it happens exactly once.
        self._lifecycle_lock = threading.Lock()
        # Guard for __next__() to prevent concurrent iteration.
        self._iteration_lock = threading.Lock()
        # True only while __next__() is actively waiting for provider output.
        self._next_in_progress = False

    def __repr__(self) -> str:
        return f"<StreamConsumer text={self._text!r} closed={self._closed}>"

    def __iter__(self) -> "StreamConsumer":
        return self

    def _install_watchdog_callback(self, callback: Callable[[int], None]) -> None:
        self._watchdog_callback = callback

    def _arm_watchdog_locked(self) -> None:
        if self._watchdog_retired or self._watchdog_callback is None:
            return
        if self._watchdog is not None:
            self._watchdog.cancel()
        self._watchdog_generation += 1
        generation = self._watchdog_generation
        timer = threading.Timer(
            self._watchdog_timeout, self._watchdog_callback, args=(generation,)
        )
        timer.daemon = True
        self._watchdog = timer
        timer.start()

    def _arm_watchdog(self) -> None:
        with self._lifecycle_lock:
            self._arm_watchdog_locked()

    def _suspend_watchdog_locked(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        # Invalidate any callback that was already scheduled.
        self._watchdog_generation += 1

    def _retire_watchdog_locked(self) -> None:
        self._watchdog_retired = True
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        self._watchdog_generation += 1

    def _retire_watchdog(self) -> None:
        with self._lifecycle_lock:
            self._retire_watchdog_locked()

    def __next__(self) -> str:
        while True:
            with self._lifecycle_lock:
                if self._closed or self._turn_released:
                    raise StopIteration
                # Suspend inactivity watchdog while actively waiting for output.
                self._next_in_progress = True
                self._suspend_watchdog_locked()

            try:
                item = self._token_queue.get(timeout=0.1)
            except queue.Empty:
                with self._lifecycle_lock:
                    self._next_in_progress = False
                    done = self._worker_done.is_set() and self._token_queue.empty()
                    if not done and not self._closed and not self._turn_released:
                        self._arm_watchdog_locked()
                if done:
                    raise StopIteration
                continue
            finally:
                # Ensure flag is cleared if we exit unexpectedly before re-arming.
                # Normal paths below re-arm/retire and also clear as needed.
                pass

            # Successful dequeue: no longer waiting inside next().
            with self._lifecycle_lock:
                self._next_in_progress = False

            if isinstance(item, BaseException):
                self._retire_watchdog()
                self._alan._set_turn_state("failed")
                self._cancel.set()
                self._finalize(completed=False, cancelled=True)
                raise item

            if item is _STREAM_END:
                self._retire_watchdog()
                self._completed = True
                self._alan._set_turn_state("completed")
                self._finalize(completed=True, cancelled=False)
                raise StopIteration

            if self._cancel.is_set():
                self._retire_watchdog()
                self._cancelled = True
                self._alan._set_turn_state("cancellation_requested")
                self._finalize(completed=False, cancelled=True)
                raise StopIteration

            # Chunk delivered successfully: return to idle state and re-arm.
            with self._lifecycle_lock:
                if self._closed or self._cancel.is_set() or self._watchdog_retired:
                    # Terminal/closing transition won the race; retire instead.
                    self._retire_watchdog_locked()
                else:
                    self._arm_watchdog_locked()
            self._parts.append(item)
            return item

    def close(self) -> None:
        """Signal cancellation, wait for worker termination, release ownership.

        Must be called when the consumer is done with the stream, whether or
        not next() was ever called.  Safe to call multiple times.

        Turn ownership is released ONLY after the generation worker has
        confirmed termination via worker_done.  If the wait times out, ownership
        is NOT released -- the turn remains owned to prevent another turn from
        starting while the worker is still active.  Subsequent calls to close()
        will retry releasing ownership once the worker has terminated.
        """
        with self._lifecycle_lock:
            if self._turn_released:
                self._retire_watchdog_locked()
                return
            if not self._closed:
                self._closed = True
                self._retire_watchdog_locked()
                self._alan._set_turn_state("terminated")
                self._cancel.set()

        # Wait for the worker to terminate before releasing ownership.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if worker_terminated:
            # Worker completed within timeout -- release ownership now.
            with self._lifecycle_lock:
                if self._turn_released:
                    return
                self._turn_released = True
            with self._alan._turn_cond:
                self._alan._turn_deadline = None
                self._alan._turn_cancel = None
            self._alan._release_turn()
            return

        # Worker did not terminate within 30 seconds.  Start a daemon thread
        # that will wait indefinitely for the worker and release ownership
        # when it finally terminates.  This guarantees ownership is released
        # even if the consumer never calls close() again after the timeout.
        release_thread = threading.Thread(
            target=self._release_on_worker_done, daemon=True, name="stream-cleanup"
        )
        release_thread.start()
        self._alan._set_turn_state("termination_timeout")

    def _release_on_worker_done(self) -> None:
        """Wait for worker termination and release turn ownership.

        Called as a daemon thread from close() when the initial 30-second wait
        times out.  Ensures ownership is released even if the consumer never
        calls close() again after the timeout.
        """
        self._worker_done.wait()  # Wait indefinitely -- no timeout
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        with self._alan._turn_cond:
            self._alan._turn_deadline = None
            self._alan._turn_cancel = None
        self._alan._release_turn()

    def __del__(self) -> None:
        """Best-effort cleanup if close() was not called."""
        try:
            self.close()
        except Exception:  # noqa: BLE001 - best effort in destructor
            pass

    def _finalize(self, completed: bool, cancelled: bool) -> None:
        """Record the turn atomically under lock.

        Only successful completion (not interrupted by cancellation,
        exception, or consumer close) writes to history and memory.
        Always releases turn ownership after the worker has terminated.
        """
        self._retire_watchdog()
        if completed and not cancelled:
            with self._alan._lock:
                reply = "".join(self._parts)
                self._alan._remember(self._text, reply)
                try:
                    writes = self._orchestrator.store_turn(
                        self._text, reply, session_id=self._session_id,
                        remember=self._remember,
                    )
                except Exception:
                    writes = []
                self._alan._store_memory(writes)

        # Ensure the generation worker has terminated before releasing
        # turn ownership.  This guarantees the provider iterator has been
        # closed and no background thread is still running for this turn.
        # If the wait times out, start a daemon thread that will wait
        # indefinitely and release ownership when the worker eventually
        # terminates -- even if the consumer never calls close() again.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if not worker_terminated:
            self._alan._set_turn_state("termination_timeout")
            threading.Thread(
                target=self._release_on_worker_done, daemon=True,
                name="stream-cleanup-finalize",
            ).start()
            return
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        self._alan._release_turn()'''

if old not in text:
    print('NOT FOUND')
    sys.exit(1)
text = text.replace(old, new)
with open(path, 'w', encoding='utf-8', newline='\n') as f:
    f.write(text)
print('StreamConsumer patched')