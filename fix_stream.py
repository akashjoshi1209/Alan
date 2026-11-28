import sys

path = r"C:\work\Alan\src\alan\assistant.py"
with open(path, 'r', encoding='utf-8') as f:
    text = f.read()

old = r'''        cancel = threading.Event()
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

        # Watchdog callback: cancel the worker and release turn ownership
        # once the worker has terminated.  This handles abandoned consumers
        # that never call close() or exhaust the generator.
        def watchdog_callback():
            # If next() is currently waiting for a chunk from the provider,
            # re-arm the watchdog instead of cancelling.  Only truly abandoned
            # consumers (not calling next() at all) should be cancelled.
            with consumer._lifecycle_lock:
                if consumer._next_in_progress:
                    watchdog.cancel()
                    watchdog = threading.Timer(watchdog_timeout, watchdog_callback)
                    watchdog.daemon = True
                    watchdog.start()
                    return
            cancel.set()
            threading.Thread(
                target=consumer._release_on_worker_done, daemon=True,
                name="stream-watchdog-release"
            ).start()

        watchdog = threading.Timer(watchdog_timeout, watchdog_callback)
        watchdog.daemon = True
        watchdog.start()

        try:
            # Phase 1: snapshot under lock, then release.  All shared state we
            # need is captured here so the worker can stream without touching
            # shared state.
            with self._lock:
                self._sync_observer_session()
                orchestrator = self.runtime.orchestrator
                needs_capability = orchestrator.requires_capability(text)
                routed = self.runtime.router.providers

                model = None
                context = ""
                system = self.system_prompt
                history_snapshot = list(self.history)
                session_id = self.session_id

                if routed:
                    model = routed[0]
                    if self.memory is not None and self.settings.memory.auto_recall:
                        try:
                            context = self.memory.context_block(
                                text,
                                # Streaming mirrors the orchestrator's recall: the
                                # operator's top_k, the operator's budget, and the
                                # session so a just-run tool outranks an older
                                # near-duplicate.
                                top_k=self.settings.memory.top_k,
                                max_chars=self.settings.memory.max_context_tokens * 4,
                                session_id=session_id,
                            )
                        except TypeError:
                            # The provider predates session-aware recall. Degrade to
                            # the unranked call rather than to no memory at all.
                            try:
                                context = self.memory.context_block(
                                    text,
                                    max_chars=self.settings.memory.max_context_tokens * 4,
                                )
                            except Exception:
                                context = ""
                        except Exception:
                            context = ""

                lessons = orchestrator.lesson_hint(text)
                if lessons:
                    system = f"{system}\n\n{lessons}"
                if context:
                    system = f"{system}\n\n{context}"

            # Phase 2: capability check -- delegate to ask() if a tool is needed.
            # Since stream() already owns the turn, ask() re-enters via
            # _claim_turn() (same-thread reentrant) without releasing
            # ownership, so there is no gap where another thread could claim.
            if needs_capability:
                self._set_turn_state("active")
                watchdog.cancel()
                try:
                    reply = self.ask(text, remember=remember)
                finally:
                    self._release_turn()
                return iter([reply])

            if model is None:
                watchdog.cancel()
                self._release_turn()
                return iter(
                    ["[no model backend available; run scripts\\run.ps1 or add a key]"]
                )

            # Phase 3: spawn generation worker.  The worker owns turn ownership
            # during generation -- the consumer-facing iterator does not.
            def worker(consumer: StreamConsumer) -> None:
                """Execute the provider stream and push chunks to the queue.

                Runs in a dedicated thread.  Owns turn ownership until it
                reaches a confirmed terminal state.  Checks cancel before each
                queue put so a full queue cannot prevent cancellation.
                """
                stream_iter = None
                try:
                    user_message = {"role": "user", "content": text}
                    messages = [*history_snapshot, user_message]
                    stream_iter = _stream(model, messages, system, cancel)
                    for chunk in stream_iter:
                        if cancel.is_set():
                            break
                        try:
                            token_queue.put(chunk, timeout=0.1)
                        except queue.Full:
                            if cancel.is_set():
                                break
                    if not cancel.is_set():
                        try:
                            token_queue.put(_STREAM_END, timeout=0.1)
                        except queue.Full:
                            pass
                except BaseException as exc:
                    # Put the exception in the queue so the consumer can see it.
                    try:
                        token_queue.put(exc, timeout=0.1)
                    except queue.Full:
                        pass
                finally:
                    # Always close the provider's stream iterator to release
                    # network resources (HTTP connections, TLS sessions).
                    # This MUST happen before worker_done.set() so that the
                    # consumer never observes stream termination before the
                    # provider's resources are fully released.
                    if stream_iter is not None:
                        try:
                            stream_iter.close()
                        except AttributeError:
                            # Iterator doesn't have close() - not an error
                            pass
                        except Exception as exc:
                            # Providers whose close() raises - record the error
                            consumer._cleanup_error = exc
                    # worker_done.set() is the LAST action in the worker.
                    # It signals that the provider iterator is fully closed
                    # and no further chunks will be produced.
                    worker_done.set()

            # Create StreamConsumer before starting the worker so the worker
            # can record provider cleanup errors on it.
            consumer = StreamConsumer(
                alan=self,
                text=text,
                remember=remember,
                session_id=session_id,
                cancel=cancel,
                token_queue=token_queue,
                worker_done=worker_done,
                orchestrator=orchestrator,
                watchdog=watchdog,
                watchdog_timeout=watchdog_timeout,
                watchdog_callback=watchdog_callback,
            )

            # Watchdog callback: cancel the worker and release turn ownership
            # once the worker has terminated.  This handles the case where the
            # consumer abandons the stream without calling close() or
            # exhausting the generator.
            def watchdog_callback():
                cancel.set()
                threading.Thread(
                    target=consumer._release_on_worker_done, daemon=True,
                    name="stream-watchdog-release"
                ).start()

            watchdog = threading.Timer(watchdog_timeout, watchdog_callback)
            watchdog.daemon = True
            watchdog.start()

            worker_thread = threading.Thread(target=worker, args=(consumer,), daemon=True)
            worker_thread.start()

            return consumer'''

new = r'''        cancel = threading.Event()
        token_queue: "queue.Queue[object]" = queue.Queue(
            maxsize=_STREAM_QUEUE_MAXSIZE
        )
        worker_done = threading.Event()

        # Watchdog timer for abandoned consumers.  If the consumer never calls
        # close() and stops iterating, the watchdog fires after the deadline
        # and sets cancel, allowing the worker to terminate and ownership to
        # be released.  The watchdog is suspended while __next__() is waiting
        # for provider output and re-armed on successful chunk delivery.
        watchdog_timeout = 3.0

        try:
            # Phase 1: snapshot under lock, then release.  All shared state we
            # need is captured here so the worker can stream without touching
            # shared state.
            with self._lock:
                self._sync_observer_session()
                orchestrator = self.runtime.orchestrator
                needs_capability = orchestrator.requires_capability(text)
                routed = self.runtime.router.providers

                model = None
                context = ""
                system = self.system_prompt
                history_snapshot = list(self.history)
                session_id = self.session_id

                if routed:
                    model = routed[0]
                    if self.memory is not None and self.settings.memory.auto_recall:
                        try:
                            context = self.memory.context_block(
                                text,
                                # Streaming mirrors the orchestrator's recall: the
                                # operator's top_k, the operator's budget, and the
                                # session so a just-run tool outranks an older
                                # near-duplicate.
                                top_k=self.settings.memory.top_k,
                                max_chars=self.settings.memory.max_context_tokens * 4,
                                session_id=session_id,
                            )
                        except TypeError:
                            # The provider predates session-aware recall. Degrade to
                            # the unranked call rather than to no memory at all.
                            try:
                                context = self.memory.context_block(
                                    text,
                                    max_chars=self.settings.memory.max_context_tokens * 4,
                                )
                            except Exception:
                                context = ""
                        except Exception:
                            context = ""

                lessons = orchestrator.lesson_hint(text)
                if lessons:
                    system = f"{system}\n\n{lessons}"
                if context:
                    system = f"{system}\n\n{context}"

            # Phase 2: capability check -- delegate to ask() if a tool is needed.
            # Since stream() already owns the turn, ask() re-enters via
            # _claim_turn() (same-thread reentrant) without releasing
            # ownership, so there is no gap where another thread could claim.
            if needs_capability:
                self._set_turn_state("active")
                try:
                    reply = self.ask(text, remember=remember)
                finally:
                    self._release_turn()
                return iter([reply])

            if model is None:
                self._release_turn()
                return iter(
                    ["[no model backend available; run scripts\\run.ps1 or add a key]"]
                )

            # Phase 3: spawn generation worker.  The worker owns turn ownership
            # during generation -- the consumer-facing iterator does not.
            def worker(consumer: StreamConsumer) -> None:
                """Execute the provider stream and push chunks to the queue.

                Runs in a dedicated thread.  Owns turn ownership until it
                reaches a confirmed terminal state.  Checks cancel before each
                queue put so a full queue cannot prevent cancellation.
                """
                stream_iter = None
                try:
                    user_message = {"role": "user", "content": text}
                    messages = [*history_snapshot, user_message]
                    stream_iter = _stream(model, messages, system, cancel)
                    for chunk in stream_iter:
                        if cancel.is_set():
                            break
                        try:
                            token_queue.put(chunk, timeout=0.1)
                        except queue.Full:
                            if cancel.is_set():
                                break
                    if not cancel.is_set():
                        try:
                            token_queue.put(_STREAM_END, timeout=0.1)
                        except queue.Full:
                            pass
                except BaseException as exc:
                    # Put the exception in the queue so the consumer can see it.
                    try:
                        token_queue.put(exc, timeout=0.1)
                    except queue.Full:
                        pass
                finally:
                    # Always close the provider's stream iterator to release
                    # network resources (HTTP connections, TLS sessions).
                    # This MUST happen before worker_done.set() so that the
                    # consumer never observes stream termination before the
                    # provider's resources are fully released.
                    if stream_iter is not None:
                        try:
                            stream_iter.close()
                        except AttributeError:
                            # Iterator doesn't have close() - not an error
                            pass
                        except Exception as exc:
                            # Providers whose close() raises - record the error
                            consumer._cleanup_error = exc
                    # worker_done.set() is the LAST action in the worker.
                    # It signals that the provider iterator is fully closed
                    # and no further chunks will be produced.
                    worker_done.set()

            # Create StreamConsumer before starting the worker so the worker
            # can record provider cleanup errors on it.
            consumer = StreamConsumer(
                alan=self,
                text=text,
                remember=remember,
                session_id=session_id,
                cancel=cancel,
                token_queue=token_queue,
                worker_done=worker_done,
                orchestrator=orchestrator,
                watchdog_timeout=watchdog_timeout,
            )

            def watchdog_callback(generation: int) -> None:
                should_cancel = False
                with consumer._lifecycle_lock:
                    if (
                        consumer._watchdog_generation == generation
                        and not consumer._watchdog_retired
                        and not consumer._next_in_progress
                    ):
                        consumer._watchdog_retired = True
                        consumer._watchdog = None
                        should_cancel = True
                if should_cancel:
                    cancel.set()
                    threading.Thread(
                        target=consumer._release_on_worker_done,
                        daemon=True,
                        name="stream-watchdog-release",
                    ).start()

            consumer._install_watchdog_callback(watchdog_callback)
            consumer._arm_watchdog()

            worker_thread = threading.Thread(
                target=worker, args=(consumer,), daemon=True
            )
            worker_thread.start()

            return consumer'''

if old not in text:
    print('NOT FOUND')
    sys.exit(1)
text = text.replace(old, new)
with open(path, 'w', encoding='utf-8', newline='\n') as f:
    f.write(text)
print('stream() patched')