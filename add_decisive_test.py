import textwrap

path = r"C:\work\Alan\tests\test_neon_concurrency_phase1.py"
with open(path, 'r', encoding='utf-8') as f:
    content = f.read()

marker = '\n\nif __name__ == "__main__":\n    unittest.main()\n'
if marker not in content:
    raise SystemExit('marker not found')

test = r'''

    def test_next_waits_for_slow_provider_beyond_watchdog_timeout(self) -> None:
        """A consumer actively waiting inside next() must survive watchdog timeout.

        Decisive regression: watchdog is suspended while next() waits for
        provider output, so a slow provider (>3s) must not trigger abandonment.
        """
        alan, tmp = self._make_alan()
        try:
            provider_blocked = threading.Event()
            release_second = threading.Event()

            def slow_second_chunk(model, messages, system, cancel=None):
                yield "chunk-1"
                provider_blocked.set()
                release_second.wait(timeout=10.0)
                if cancel is not None and cancel.is_set():
                    return
                yield "chunk-2"

            with mock.patch(
                "alan.assistant._stream", side_effect=slow_second_chunk
            ):
                consumer = alan.stream("slow second chunk")
                self.assertEqual(next(consumer), "chunk-1")
                self.assertTrue(provider_blocked.wait(timeout=2.0))

                result: dict[str, object] = {}
                errors: list[BaseException] = []
                started = threading.Event()

                def consume_second() -> None:
                    started.set()
                    try:
                        result["value"] = next(consumer)
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)

                t = threading.Thread(target=consume_second, daemon=True)
                t.start()
                self.assertTrue(started.wait(timeout=2.0))

                # Confirm second next() is waiting while provider is blocked.
                time.sleep(0.2)
                self.assertTrue(t.is_alive(), "second next() should be waiting")
                self.assertFalse(
                    consumer._cancel.is_set(),
                    "cancel must not be requested while next() is actively waiting",
                )

                # Provider remains blocked beyond watchdog timeout (3.0s).
                time.sleep(3.8)
                self.assertTrue(
                    t.is_alive(),
                    "second next() must survive longer than watchdog timeout",
                )
                self.assertFalse(
                    consumer._cancel.is_set(),
                    "inactivity watchdog must not cancel active next() wait",
                )
                self.assertEqual(errors, [])

                release_second.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "consumer thread should complete")
                self.assertEqual(errors, [])
                self.assertEqual(result.get("value"), "chunk-2")

                # Stream should complete normally after final chunk.
                with self.assertRaises(StopIteration):
                    next(consumer)
                consumer.close()

                reply = alan.ask("after slow provider next")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()
'''

content = content.replace(marker, test + marker)
with open(path, 'w', encoding='utf-8', newline='\n') as f:
    f.write(content)
print('test added')