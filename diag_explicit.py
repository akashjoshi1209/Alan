import sys
sys.path.insert(0, 'src')
from alan.core.planner import HeuristicPlanner

p = HeuristicPlanner()
tests = [
    "Use ONLY system.info. Report system info as the actual result.",
    "Use ONLY memory.search. Search memory for my favorite color.",
    "Use ONLY filesystem.list. List this directory:\nC:\\tmp\\x\nReturn the actual result.",
    "Use ONLY filesystem.read. Read C:\\tmp\\notes.txt and return the content.",
    "Use ONLY web.open. Open https://example.com/page and return the content.",
    "Use ONLY memory.remember. Remember that I like tea.",
]
for t in tests:
    plan = p.plan(t)
    print(repr(t[:70]))
    print("  intent=%r actions=%r direct_result=%r" % (
        plan.intent, plan.actions(), getattr(plan, "direct_result", None)))
    for s in plan.steps:
        print("    step=%r args=%r" % (s.action, s.arguments))
    print()
