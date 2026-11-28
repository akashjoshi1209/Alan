import sys

with open(r'C:\work\Alan\src\alan\assistant.py', 'r') as f:
    content = f.read()

# Find and replace
old = 'target=self._release_on_worker_done, daemon=True,'
new = 'target=consumer._release_on_worker_done, daemon=True,'

if old in content:
    content = content.replace(old, new, 1)
    with open(r'C:\work\Alan\src\alan\assistant.py', 'w') as f:
        f.write(content)
    print('SUCCESS')
else:
    print('OLD STRING NOT FOUND')
    idx = content.find('target=self._release_on_worker_done')
    if idx >= 0:
        print('Found at index', idx)
        print(repr(content[idx:idx+80]))
