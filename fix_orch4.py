with open(r'C:\work\Alan\src\alan\core\orchestrator.py', 'r') as f:
    lines = f.readlines()

# Fix lines 442-449 (0-indexed 442-448) - restore proper indentation
fixes = {
    442: '        # Emit attempted provider/model info from the router\'s attempts.\n',
    443: '        attempted = ""\n',
    444: '        if self.router.attempts:\n',
    445: '            last = self.router.attempts[-1]\n',
    446: '            attempted = f"{last.provider}:{last.model}"\n',
    447: '        self.bus.emit(\n',
    448: '            Events.MODEL_COMPLETION_FAILED,\n',
    449: '            trace_id=trace,\n',
    450: '            session_id=session_id,\n',
    451: '            agent="orchestrator",\n',
    452: '            model=attempted,\n',
    453: '            duration_ms=(_t7 - _t6) * 1000,\n',
    454: '        )\n',
    455: '        return self._fail(trace, session_id, request, plan, str(exc))\n',
}

for idx, text in fixes.items():
    if idx < len(lines):
        lines[idx] = text

with open(r'C:\work\Alan\src\alan\core\orchestrator.py', 'w') as f:
    f.writelines(lines)

print("Fixed indentation in orchestrator.py")
