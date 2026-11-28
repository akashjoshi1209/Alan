with open(r'C:\work\Alan\src\alan\assistant.py', 'r') as f:
    content = f.read()

old = '''            with self._lifecycle_lock:
                if consumer._next_in_progress:
                    watchdog.cancel()
                    watchdog = threading.Timer(watchdog_timeout, watchdog_callback)
                    watchdog.daemon = True
                    watchdog.start()
                    return'''

new = '''        with consumer._lifecycle_lock:
                if consumer._next_in_progress:
                    watchdog.cancel()
                    watchdog = threading.Timer(watchdog_timeout, watchdog_callback)
                    watchdog.daemon = True
                    watchdog.start()
                    return'''

if old in content:
    content = content.replace(old, new, 1)
    with open(r'C:\work\Alan\src\alan\assistant.py', 'w') as f:
        f.write(content)
    print('SUCCESS')
else:
    print('OLD STRING NOT FOUND')
    # Debug: show what's around line 391
    lines = content.split('\n')
    for i, line in enumerate(lines[388:398], start=389):
        print(f'{i}: {line!r}')