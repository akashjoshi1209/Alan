import sys

with open(r'C:\work\Alan\src\alan\assistant.py', 'rb') as f:
    data = f.read()

# Find and replace the close() method's wait logic
old = b'''        # Wait for the worker to terminate before releasing ownership.
        # CRITICAL: If this times out, we do NOT release ownership.  The turn
        # remains owned to prevent another turn from starting while the worker
        # is still active.  Subsequent calls to close() will retry releasing
        # ownership once the worker has terminated.
        worker_terminated = self._worker_done.wait(timeout=30.0)
        if not worker_terminated:
            # Worker did not terminate in time.  Keep ownership held to
            # prevent another turn from overlapping with the still-active
            # worker.  Record the failure state.
            self._alan._set_turn_state("termination_timeout")
            return

        # Release turn ownership -- only after confirmed worker termination.
        with self._lifecycle_lock:
            if self._turn_released:
                return
            self._turn_released = True
        with self._alan._turn_cond:
            self._alan._turn_deadline = None
            self._alan._turn_cancel = None
        self._alan._release_turn()'''

new = b'''        # Wait for the worker to terminate before releasing ownership.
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
        self._alan._release_turn()'''

if old in data:
    data = data.replace(old, new, 1)
    with open(r'C:\work\Alan\src\alan\assistant.py', 'wb') as f:
        f.write(data)
    print('SUCCESS')
else:
    print('OLD STRING NOT FOUND')
    idx = data.find(b'worker_terminated = self._worker_done.wait(timeout=30.0)')
    if idx >= 0:
        print('Found at index', idx)
        print(repr(data[idx:idx+300]))
