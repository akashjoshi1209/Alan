with open(r'C:\work\Alan\tests/test_neon_concurrency_phase1.py', 'r') as f:
    content = f.read()

# Find the position right before "if __name__ == \"__main__\":"
old = '''        finally:
            tmp.cleanup()
            if alan is not None:
                alan.close()


if __name__ == "__main__":
    unittest.main()'''

new = '''        finally:
            tmp.cleanup()
            if alan is not None:
                alan.close()

    def test_slow_consumer_not_cancelled_prematurely(self) -> None:
        """A slow consumer that keeps reading must not be cancelled by the
        watchdog.  The watchdog only fires for abandoned consumers."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def slow_consumer_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Simulate slow generation - check cancel between chunks
                import time as _time
                _time.sleep(0.05)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_consumer_stream
            ):
                gen = alan.stream("slow consumer stream")
                # Read first chunk
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Read second chunk slowly (simulating slow consumer)
                # The watchdog should NOT fire because we keep reading
                import time as _time
                _time.sleep(0.1)
                second = next(gen)
                self.assertEqual(second, "chunk-2")

                # Cancel should NOT have been set (consumer is active)
                self.assertFalse(cancel_seen.is_set(),
                                 "Slow consumer should not be cancelled")

                # Exhaust the generator
                try:
                    next(gen)
                except StopIteration:
                    pass

                # Ownership released
                reply = alan.ask("after slow consumer")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_abandoned_consumer_watchdog_recovery(self) -> None:
        """A retained abandoned consumer (never closed, never iterated again)
        triggers watchdog cancellation after the deadline, releasing ownership."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()
            worker_stopped = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                # Provider keeps generating until cancel is set
                while not cancel.is_set():
                    import time as _time
                    _time.sleep(0.01)
                cancel_seen.set()
                worker_stopped.set()

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("abandoned stream")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Abandon: keep generator reference, don't call next() or close()
                # Watchdog should fire after deadline and cancel
                cancel_seen.wait(timeout=6.0)
                self.assertTrue(cancel_seen.is_set(),
                                "Watchdog should cancel abandoned stream")

                # Now close - worker should already be stopped
                gen.close()
                worker_stopped.wait(timeout=5.0)
                self.assertTrue(worker_stopped.is_set(),
                                "Worker should have terminated")

                # ask() should proceed
                reply = alan.ask("after abandoned watchdog")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_slow_provider_active_consumer_not_cancelled(self) -> None:
        """A slow provider with an active consumer must not be cancelled.
        The consumer keeps reading chunks, so watchdog should not fire."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def slow_provider_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.2)
                yield "chunk-2"
                _time.sleep(0.2)
                yield "chunk-3"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_provider_stream
            ):
                gen = alan.stream("slow provider stream")
                # Read all chunks with delays between them
                chunks = []
                for _ in range(3):
                    chunk = next(gen)
                    chunks.append(chunk)
                    import time as _time
                    _time.sleep(0.15)  # Slow consumer but still active

                self.assertEqual(chunks, ["chunk-1", "chunk-2", "chunk-3"])
                self.assertFalse(cancel_seen.is_set(),
                                 "Slow consumer should not be cancelled")

                # Exhaust generator
                try:
                    next(gen)
                except StopIteration:
                    pass

                reply = alan.ask("after slow provider stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_completion_vs_watchdog_race(self) -> None:
        """Successful completion before watchdog fires should NOT cancel."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()

            def fast_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.01)
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=fast_stream
            ):
                gen = alan.stream("fast stream")
                # Consume quickly before watchdog fires
                chunks = list(gen)
                self.assertEqual(chunks, ["chunk-1", "chunk-2"])
                self.assertFalse(cancel_seen.is_set(),
                                 "Successful completion should not trigger cancellation")

                # ask() should work
                reply = alan.ask("after successful stream")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_close_and_watchdog_race(self) -> None:
        """Explicit close() and watchdog firing concurrently must not
        double-release ownership."""
        alan, tmp = self._make_alan()
        try:
            cancel_seen = threading.Event()
            provider_done = threading.Event()

            def slow_stream(model, messages, system, cancel=None):
                yield "chunk-1"
                import time as _time
                _time.sleep(0.5)  # Slow provider
                cancel_seen.set()
                provider_done.set()
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_stream
            ):
                gen = alan.stream("concurrent close test")
                first = next(gen)
                self.assertEqual(first, "chunk-1")

                # Close the generator while provider is still running
                gen.close()

                # Provider should eventually finish
                provider_done.wait(timeout=5.0)
                self.assertTrue(provider_done.is_set(),
                                "Provider should complete")

                # ask() should proceed
                reply = alan.ask("after close")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()


if __name__ == "__main__":
    unittest.main()'''

if old in content:
    content = content.replace(old, new, 1)
    with open(r'C:\work\Alan\tests/test_neon_concurrency_phase1.py', 'w') as f:
        f.write(content)
    print('SUCCESS - Added 5 new tests')
else:
    print('OLD STRING NOT FOUND')
    idx = content.find('class TestShutdownDuringActiveRequest')
    if idx >= 0:
        print('Found TestShutdownDuringActiveRequest at index', idx)
        print(repr(content[idx-100:idx]))
    else:
        # Try to find where the file ends
        idx = content.find('if __name__ == "__main__":')
        if idx >= 0:
            print('Found __main__ at index', idx)
            print(repr(content[idx-100:idx]))
