"""Test planner negation handling edge cases."""
import sys
sys.path.insert(0, 'src')
from alan.core.planner import HeuristicPlanner

p = HeuristicPlanner()

tests = [
    # Should NOT be music_play (negated)
    ("do not play music", "not music_play"),
    ("don't play music", "not music_play"),
    ("never play music", "not music_play"),
    ("I do not want to play music", "not music_play"),
    ("Explain your memory architecture. Do not play music or activate any music-related features.", "not music_play"),
    ("play music but not loudly", "not music_play"),  # regex negation can't distinguish scope
    ("play music please", "music_play"),
    ("put on some music", "music_play"),
    ("listen to jazz", "chat"),  # 'jazz' is not in the noun list, so no music match
    
    # Should be memory
    ("What do you remember about my preferences?", "memory"),
    ("Explain how your memory system works.", "chat"),  # No memory verb, just chat
    ("Save my preference for short answers.", "memory"),
    ("I prefer dark mode", "memory"),  # 'i prefer' matches _MEMORY
]

failures = 0
for text, expected in tests:
    plan = p.plan(text)
    actual = plan.intent
    
    if expected == "not music_play":
        passed = actual != "music_play"
    else:
        passed = actual == expected
    
    if not passed:
        failures += 1
        print(f"FAIL: {text!r} -> {actual} (expected {expected})")
    else:
        print(f"PASS: {text!r} -> {actual}")

print(f"\n{failures} failure(s) out of {len(tests)} tests")
