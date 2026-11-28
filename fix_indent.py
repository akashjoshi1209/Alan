with open(r'C:\work\Alan\src\alan\assistant.py', 'r') as f:
    lines = f.readlines()

# Find the watchdog_callback function and fix indentation
# Line 387 (0-indexed 386) is '        def watchdog_callback():\n'
# We need to fix lines 391 onwards
for i, line in enumerate(lines):
    if i >= 386 and i <= 405:
        print(f'{i+1}: {repr(line)}')