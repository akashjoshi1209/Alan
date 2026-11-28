import sys

with open(r'C:\work\Alan\src\alan\assistant.py', 'r') as f:
    data = f.read()

old = '''        import time as _time

        # Claim turn ownership eagerly -- blocks if another turn is active.
        # This executes when stream() is called, not when the generator is
        # first iterated, so ask() blocks immediately if a stream is active.
        self._claim_turn()

        cancel = threading.Event()
        token_queue: "queue.Queue[object]" = queue.Queue(
            maxsize=_STREAM_QUEUE_MAXSIZE
        )
        worker_done = threading.Event()

        # Watchdog timer for abandoned consumers.  If the consumer never calls
        # close() and stops iterating, the watchdog fires after the deadline
        # and sets cancel, allowing the worker to terminate and ownership to
        # be released.  The consumer resets the watchdog on every next() call,
        # so only truly abandoned consumers are cancelled.
        watchdog_timeout = 3.0
        watchdog = threading.Timer(watchdog_timeout, cancel.set)
        watchdog.daemon = True
        watchdog.start()

        try:'''

new = '''        import time as _time

        # Claim turn ownership eagerly -- blocks if another turn is active.
        # This executes when stream() is called, not when the generator is
        # first iterated, so ask() blocks immediately if a stream is active.
        self._claim_turn()

        cancel = threading.Event()
        token_queue: "queue.Queue[object]" = queue.Queue(
            maxsize=_STREAM_QUEUE_MAXSIZE
        )
        worker_done = threading.Event()

        # Watchdog timer for abandoned consumers.  If the consumer never calls
        # close() and stops iterating, the watchdog fires after the deadline
        # and sets cancel, allowing the worker to terminate and ownership to
        # be released.  The consumer resets the watchdog on every next() call,
        # so only truly abandoned consumers are cancelled.
        watchdog_timeout = 3.0

        # Create StreamConsumer before starting the worker so the worker
        # can record provider cleanup errors on it.  The watchdog callback
        # below references this consumer to release turn ownership when the
        # worker has terminated, even if the consumer never calls close().
        consumer = StreamConsumer(
            alan=self,
            text=text,
            remember=remember,
            session_id=session_id,
            cancel=cancel,
            token_queue=token_queue,
            worker_done=worker_done,
            orchestrator=orchestrator,
            watchdog=None,
            watchdog_timeout=watchdog_timeout,
        )

        # Watchdog callback: cancel the worker and release turn ownership
        # once the worker has terminated.  This handles abandoned consumers
        # that never call close() or exhaust the generator.
        def watchdog_callback():
            cancel.set()
            threading.Thread(
                target=consumer._release_on_worker_done, daemon=True,
                name="stream-watchdog-release"
            ).start()

        watchdog = threading.Timer(watchdog_timeout, watchdog_callback)
        watchdog.daemon = True
        watchdog.start()

        try:'''

if old in data:
    data = data.replace(old, new, 1)
    with open(r'C:\work\Alan\src\alan\assistant.py', 'w') as f:
        f.write(data)
    print('SUCCESS')
else:
    print('OLD STRING NOT FOUND')
    # Show what's around line 364
    lines = data.split('\n')
    for i in range(363, 387):
        print(f'{i+1}: {repr(lines[i])}')
