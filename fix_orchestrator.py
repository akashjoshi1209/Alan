with open(r'C:\work\Alan\src\alan\core\orchestrator.py', 'r') as f:
    content = f.read()

old = '''        private = self._privacy_required(request, plan)
        routing = RoutingRequest(
            category=plan.category,
            complexity=plan.complexity,
            local_only=private and self.config.local_only,
        )

        _t4 = time.perf_counter()
        try:
            model = self.router.route(routing)
        except NoModelAvailable as exc:
            # A private request with no local model must not silently fall
            # through to a cloud one. Say what happened and how to allow it.
            if private and self.config.local_only:
                return self._fail(
                    trace, session_id, request, plan,
                    f"model unavailable: {exc} This request touches your memory, so Alan will not send it to a cloud model. Start Ollama (scripts\\\\run.ps1) or set permissions.local_only = false to allow it deliberately.",
                )
            return self._fail(
                trace, session_id, request, plan, f"model unavailable: {exc}"
            )
        _t5 = time.perf_counter()
        self.bus.emit(
            Events.MODEL_ROUTED,
            trace_id=trace,
            session_id=session_id,
            agent="orchestrator",
            model=model.describe(),
            duration_ms=(_t5 - _t4) * 1000,
            local=model.local,
        )

        # The operator has already said local_only = false and this request is
        # private. It will go out. Record that it did, so the trace shows it.
        if private and not self.config.local_only and not model.local:
            self.bus.emit(
                Events.MODEL_STARTED,
                trace_id=trace,
                session_id=session_id,
                agent="orchestrator",
                model=model.describe(),
                note="private request sent to a remote model by operator setting",
            )

        # 4/5/6. Execute the plan. Capabilities that need a tool are invoked
        #        through the registry, which gates them; a denial becomes an
        #        observation and the run continues.
        observations: list[str] = []
        steps_run: list[str] = []
        for step in plan.steps:
            # Memory actions were already decided above; re-running them here
            # would recall twice and remember before the answer exists.
            if step.action in ("recall", "remember", "forget", "memory.search", "memory.remember"):
                continue
            outcome = self._execute_step(
                step,
                request,
                model,
                trace,
                session_id,
                observations,
                plan,
                broken,
                allowed_tools=allowed_tools,
            )
            steps_run.append(step.action)
            if outcome is False:
                self.bus.emit(
                    Events.RECOVERY_APPLIED,
                    trace_id=trace,
                    step=step.action,
                    # "Degraded", not "skipped": a step that ran and came back
                    # empty (a delegation with outstanding work) did not get
                    # skipped, it failed to deliver, and that is the version an
                    # operator reading the trace needs.
                    action="capability degraded",
                )

        # 7b (moved up). Memory decision *before* the model answers, so the
        # model knows whether a write committed and can confirm or deny it
        # truthfully. Never report a successful save without a committed result.
        _t7b = time.perf_counter()
        memory_written, memory_failed_writes = self._memory_decision(
            request, "", plan, trace, session_id, remember,
        )
        _t7c = time.perf_counter()
        self.bus.emit(
            Events.MEMORY_DECIDED,
            trace_id=trace,
            session_id=session_id,
            duration_ms=(_t7c - _t7b) * 1000,
            writes=len(memory_written),
            failed_writes=memory_failed_writes,
        )

        # 7. Answer.
        system = self._system_prompt(plan, recalled, observations, lesson_block)
        # Tell the model whether a memory write committed, so it never claims
        # a save that did not happen.
        if memory_failed_writes:
            system += (
                f"\\n\\nNOTE: A memory write for this request failed "
                f"({memory_failed_writes} failure(s)). Do not tell the user "
                f"the fact was saved; say it could not be stored."
            )
        elif memory_written:
            system += (
                f"\\n\\nNOTE: {len(memory_written)} memory item(s) were "
                f"successfully stored. You may confirm this to the user."
            )

        messages = [{"role": "user", "content": request}]
        _t6 = time.perf_counter()
        try:
            reply, used, meta = self.router.complete(
                messages,
                system=system,
                request=routing,
                trace_id=trace,
                agent=agent,
            )
        except NoModelAvailable as exc:
            _t7 = time.perf_counter()
            # Emit attempted provider/model info from the router's attempts.
            attempted = ""
            if self.router.attempts:
                last = self.router.attempts[-1]
                attempted = f"{last.provider}:{last.model}"
            self.bus.emit(
                Events.MODEL_COMPLETION_FAILED,
                trace_id=trace,
                session_id=session_id,
                agent="orchestrator",
                model=attempted,
                duration_ms=(_t7 - _t6) * 1000,
            )
            return self._fail(
                trace, session_id, request, plan, str(exc)
            )
        _t7 = time.perf_counter()
        self.bus.emit(
            Events.MODEL_COMPLETED,
            trace_id=trace,
            session_id=session_id,
            agent="orchestrator",
            model=used.describe(),
            duration_ms=(_t7 - _t6) * 1000,
            retry_count=meta.get("retry_count", 0),
            fallback=meta.get("fallback", False),
        )'''

new = '''        private = self._privacy_required(request, plan)
        routing = self.routing.resolve_once(
            trace_id=trace,
            category=plan.category,
            complexity=plan.complexity,
            local_only=private and self.config.local_only,
            allow_remote=True,
            max_cost=None,
        )
        _t4 = time.perf_counter()
        try:
            reply, used, meta = self.router.complete(
                messages,
                system=system,
                prepared=routing,
                trace_id=trace,
                agent=agent,
            )
        except NoModelAvailable as exc:
            _t7 = time.perf_counter()
            # Emit attempted provider/model info from the router's attempts.
            attempted = ""
            if self.router.attempts:
                last = self.router.attempts[-1]
                attempted = f"{last.provider}:{last.model}"
            self.bus.emit(
                Events.MODEL_COMPLETION_FAILED,
                trace_id=trace,
                session_id=session_id,
                agent="orchestrator",
                model=attempted,
                duration_ms=(_t7 - _t6) * 1000,
            )
            return self._fail(
                trace, session_id, request, plan, str(exc)
            )
        _t7 = time.perf_counter()
        self.bus.emit(
            Events.MODEL_COMPLETED,
            trace_id=trace,
            session_id=session_id,
            agent="orchestrator",
            model=used.describe(),
            duration_ms=(_t7 - _t6) * 1000,
            retry_count=meta.get("retry_count", 0),
            fallback=meta.get("fallback", False),
        )'''

if old not in content:
    print("OLD NOT FOUND!")
else:
    content = content.replace(old, new)
    with open(r'C:\work\Alan\src\alan\core\orchestrator.py', 'w') as f:
        f.write(content)
    print("Orchestrator updated successfully")
