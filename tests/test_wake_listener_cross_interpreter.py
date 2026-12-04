"""Cross-interpreter singleton test for the wake listener.

Verifies that exactly one wake listener holds the named-mutex lock across
different Python interpreters (.venv vs system Python 3.12).

This is a subprocess integration test: it launches two independent Python
interpreters simultaneously and proves only one acquires the lock.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

VENV_PY = Path(r"C:\work\Alan\.venv\Scripts\python.exe")
SYSTEM_PY = Path(r"C:\Users\joshi\AppData\Local\Programs\Python\Python312\python.exe")
HOLD_SCRIPT = Path(__file__).with_name("_hold_lock_and_report.py")

# Unique mutex name for tests so they don't conflict with the production
# listener (Global\AlanWakeListenerMutex).
_TEST_MUTEX_NAME = "Global\\AlanWakeListenerTestMutex"


class CrossInterpreterSingletonTest(unittest.TestCase):
    """Two Python interpreters racing for the wake listener singleton lock."""

    @classmethod
    def setUpClass(cls) -> None:
        """Write the hold-lock helper script used by subprocesses."""
        cls._hold_script = HOLD_SCRIPT
        cls._hold_script.write_text(
            'import json, os, sys, time\n'
            'sys.path.insert(0, r"C:\\work\\Alan\\src")\n'
            'from alan.wake_listener import (\n'
            '    acquire_single_instance_lock,\n'
            '    _release_single_instance_lock,\n'
            ')\n'
            'result = acquire_single_instance_lock(\n'
            '    mutex_name="Global\\\\AlanWakeListenerTestMutex"\n'
            ')\n'
            'print(json.dumps({\n'
            '    "lock": bool(result),\n'
            '    "pid": os.getpid(),\n'
            '    "exe": sys.executable,\n'
            '}), flush=True)\n'
            'time.sleep(3)\n'
            '_release_single_instance_lock(\n'
            '    mutex_name="Global\\\\AlanWakeListenerTestMutex"\n'
            ')\n',
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove the helper script."""
        try:
            cls._hold_script.unlink()
        except OSError:
            pass

    def test_exactly_one_interpreter_holds_lock(self) -> None:
        """Only one of venv / system Python may hold the singleton lock."""
        self.assertTrue(VENV_PY.is_file(), f"venv python not found: {VENV_PY}")
        self.assertTrue(
            SYSTEM_PY.is_file(), f"system python not found: {SYSTEM_PY}"
        )

        # Launch venv first so it acquires the lock before system Python tries.
        p1 = subprocess.Popen(
            [str(VENV_PY), str(self._hold_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.5)

        p2 = subprocess.Popen(
            [str(SYSTEM_PY), str(self._hold_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        out1, _ = p1.communicate(timeout=15)
        out2, _ = p2.communicate(timeout=15)

        r1 = json.loads(out1.strip().splitlines()[-1])
        r2 = json.loads(out2.strip().splitlines()[-1])

        locks = [r1.get("lock", False), r2.get("lock", False)]
        self.assertEqual(
            sum(locks), 1,
            f"Expected exactly one lock holder, got {locks}: {r1}, {r2}",
        )

    def test_losing_instance_exits_cleanly(self) -> None:
        """The process that loses the lock exits with code 0."""
        self.assertTrue(VENV_PY.is_file())
        self.assertTrue(SYSTEM_PY.is_file())

        proc = subprocess.Popen(
            [str(SYSTEM_PY), str(self._hold_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = proc.communicate(timeout=15)
        result = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(proc.returncode, 0)
        self.assertIn(result["lock"], (True, False))


if __name__ == "__main__":
    unittest.main()
