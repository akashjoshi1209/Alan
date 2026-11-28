path = r"C:\work\Alan\tests\test_neon_concurrency_phase1.py"
with open(path, 'r', encoding='utf-8') as f:
    content = f.read()

marker = '\n\nif __name__ == "__main__":\n    unittest.main()\n'
if marker not in content:
    raise SystemExit('marker not found')

tests = r'''

    def test_queue_empty_polling_does_not_rearm_watchdog_while_waiting(self) -> None:
        """Multiple empty queue polls inside next() must not re-arm watchdog."""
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
                consumer = alan.stream("empty poll wait")
                self.assertEqual(next(consumer), "chunk-1")
                self.assertTrue(provider_blocked.wait(timeout=2.0))

                arm_count = 0
                original_arm = consumer._arm_watchdog_locked

                def counting_arm():
                    nonlocal arm_count
                    arm_count += 1
                    return original_arm()

                consumer._arm_watchdog_locked = counting_arm  # type: ignore[assignment]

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

                # Allow multiple queue.get(timeout=0.1) Empty polls while waiting.
                time.sleep(0.7)
                self.assertTrue(t.is_alive(), "next() should still be waiting")
                self.assertFalse(consumer._cancel.is_set())
                # No re-arm should occur while actively waiting inside next().
                self.assertEqual(arm_count, 0)

                release_second.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(result.get("value"), "chunk-2")
                with self.assertRaises(StopIteration):
                    next(consumer)
                consumer.close()

                reply = alan.ask("after empty poll wait")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()

    def test_outstanding_next_paused_after_empty_cannot_be_cancelled(self) -> None:
        """Pause consumer after queue.Empty; watchdog must not cancel it."""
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
                consumer = alan.stream("paused empty")
                self.assertEqual(next(consumer), "chunk-1")
                self.assertTrue(provider_blocked.wait(timeout=2.0))

                pause_after_empty = threading.Event()
                resume_after_empty = threading.Event()
                consumer._test_pause_after_empty = pause_after_empty
                consumer._test_resume_after_empty = resume_after_empty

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
                self.assertTrue(pause_after_empty.wait(timeout=2.0))

                # Paused after queue.Empty handling while still inside next().
                self.assertTrue(consumer._next_in_progress)
                self.assertIsNone(consumer._watchdog)
                self.assertFalse(consumer._watchdog_retired)
                self.assertFalse(consumer._cancel.is_set())

                # Exceed watchdog timeout while paused in outstanding next().
                time.sleep(3.8)
                self.assertTrue(t.is_alive(), "paused outstanding next() must survive")
                self.assertTrue(consumer._next_in_progress)
                self.assertIsNone(consumer._watchdog)
                self.assertFalse(consumer._cancel.is_set())
                self.assertEqual(errors, [])

                resume_after_empty.set()
                release_second.set()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(result.get("value"), "chunk-2")
                with self.assertRaises(StopIteration):
                    next(consumer)
                consumer.close()

                reply = alan.ask("after paused empty")
                self.assertIsInstance(reply, str)
        finally:
            tmp.cleanup()
            alan.close()
'''

content = content.replace(marker, tests + marker)
with open(path, 'w', encoding='utf-8', newline='\n') as f:
    f.write(content)
print('tests added')