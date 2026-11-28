with open(r'C:\work\Alan\src\alan\core\orchestrator.py', 'r') as f:
    lines = f.readlines()

start = 395  # 0-indexed
end = 515    # exclusive

new_lines = [
    '        private = self._privacy_required(request, plan)\n',
    '        routing = self.routing.resolve_once(\n',
    '            trace_id=trace,\n',
    '            category=plan.category,\n',
    '            complexity=plan.complexity,\n',
    '            local_only=private and self.config.local_only,\n',
    '            allow_remote=True,\n',
    '            max_cost=None,\n',
    '        )\n',
    '        _t4 = time.perf_counter()\n',
    '        try:\n',
    '            reply, used, meta = self.router.complete(\n',
    '                messages,\n',
    '                system=system,\n',
    '                prepared=routing,\n',
    '                trace_id=trace,\n',
    '                agent=agent,\n',
    '            )\n',
    '        except NoModelAvailable as exc:\n',
    '            _t7 = time.perf_counter()\n',
    '            # Emit attempted provider/model info from the router\\'s attempts.\n',
    '            attempted = ""\n',
    '            if self.router.attempts:\n',
    '                last = self.router.attempts[-1]\n',
    '                attempted = f"{last.provider}:{last.model}"\n',
    '            self.bus.emit(\n',
    '                Events.MODEL_COMPLETION_FAILED,\n',
    '                trace_id=trace,\n',
    '                session_id=session_id,\n',
    '                agent="orchestrator",\n',
    '                model=attempted,\n',
    '                duration_ms=(_t7 - _t6) * 1000,\n',
    '            )\n',
    '            return self._fail(\n',
    '                trace, session_id, request, plan, str(exc)\n',
    '            )\n',
    '        _t7 = time.perf_counter()\n',
    '        self.bus.emit(\n',
    '            Events.MODEL_COMPLETED,\n',
    '            trace_id=trace,\n',
    '            session_id=session_id,\n',
    '            agent="orchestrator",\n',
    '            model=used.describe(),\n',
    '            duration_ms=(_t7 - _t6) * 1000,\n',
    '            retry_count=meta.get("retry_count", 0),\n',
    '            fallback=meta.get("fallback", False),\n',
    '        )\n',
]

new_content = lines[:start] + new_lines + lines[end:]

with open(r'C:\work\Alan\src\alan\core\orchestrator.py', 'w') as f:
    f.writelines(new_content)

print("Orchestrator updated successfully")
