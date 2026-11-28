"""Narrow hardware-free verification for scripts\\audio-serve.ps1.

These tests exercise the real Windows launcher but never open a microphone or
speaker.  The sidecar process starts with no physical stream; the checks stop at
port ownership and process identity.  They skip on non-Windows hosts or when the
dedicated audio interpreter is unavailable.
"""
from __future__ import annotations

import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "scripts" / "audio-serve.ps1"
AUDIO_PY = ROOT / "env" / "audio" / "python" / "python.exe"
SIDECAR = ROOT / "src" / "audio_sidecar.py"
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")
START_RE = re.compile(r"audio sidecar started pid=(\d+) port=(\d+)")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_ps(script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None
    return subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def listener_pids(port: int) -> list[int]:
    result = run_ps(
        "@(Get-NetTCPConnection -LocalPort {0} -ErrorAction SilentlyContinue | "
        "Where-Object {{ $_.State -eq 'Listen' }}).OwningProcess | "
        "Where-Object {{ $_ -ne $null -and $_ -ne '' }} | "
        "ForEach-Object {{ [int]$_ }} | Sort-Object -Unique".format(port)
    )
    if result.returncode != 0:
        raise AssertionError(f"listener query failed: {result.stderr}")
    return [int(value) for value in result.stdout.split() if value.strip()]


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def process_identity(pid: int) -> tuple[str, str]:
    result = run_ps(
        "$p = Get-CimInstance Win32_Process -Filter \"ProcessId = {0}\"; "
        "if ($p) {{ \"$($p.ExecutablePath)`n$($p.CommandLine)\" }}".format(pid)
    )
    if result.returncode != 0:
        raise AssertionError(f"process query failed: {result.stderr}")
    lines = result.stdout.replace("\r", "").split("\n")
    return (lines[0] if lines else "", lines[1] if len(lines) > 1 else "")


def assert_sidecar_identity(pid: int) -> None:
    executable, command = process_identity(pid)
    expected_executable = str(AUDIO_PY).lower()
    expected_script = str(SIDECAR).lower()
    assert executable.lower() == expected_executable
    assert expected_executable in command.lower()
    assert expected_script in command.lower()


def free_port() -> int:
    # Use a non-ephemeral range so Windows cannot assign the same port to the
    # PowerShell/WMI query connections used by these tests.
    for port in range(41000, 42000):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise AssertionError("no free test port in 41000-41999")


def start_launcher(port: int, tempdir: Path):
    log_path = tempdir / f"launcher-{port}-{time.time_ns()}.log"
    handle = log_path.open("wb")
    try:
        launcher = subprocess.Popen(
            [
                POWERSHELL,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(LAUNCHER),
                "-Port",
                str(port),
            ],
            cwd=ROOT,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
    finally:
        handle.close()

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        match = START_RE.search(text)
        if match:
            assert int(match.group(2)) == port
            return launcher, int(match.group(1)), log_path
        if launcher.poll() is not None:
            raise AssertionError(f"launcher exited before start marker: {text}")
        time.sleep(0.1)
    raise AssertionError(f"launcher did not report startup: {log_path.read_text(errors='replace')}")


def stop_sidecar(pid: int) -> None:
    run_ps(f"Stop-Process -Id {pid} -Force -ErrorAction SilentlyContinue")


def stop_launcher(launcher: subprocess.Popen[bytes], sidecar_pid: int) -> None:
    stop_sidecar(sidecar_pid)
    try:
        launcher.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - failure cleanup
        launcher.kill()
        launcher.wait(timeout=5)


@unittest.skipUnless(sys.platform == "win32", "Windows launcher test")
@unittest.skipUnless(POWERSHELL, "PowerShell not found")
@unittest.skipUnless(AUDIO_PY.exists(), "dedicated audio interpreter not installed")
class TestAudioServeLauncher(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(LAUNCHER.exists())
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tempdir = Path(self._tmp.name)

    def wait_for_owner(self, port: int, pid: int) -> None:
        self.assertTrue(wait_for(lambda: listener_pids(port) == [pid], timeout=15))

    def test_a_first_launch_starts_and_owns_configured_port(self):
        port = free_port()
        self.assertEqual([], listener_pids(port))
        launcher, sidecar_pid, _ = start_launcher(port, self.tempdir)
        self.addCleanup(stop_launcher, launcher, sidecar_pid)

        self.wait_for_owner(port, sidecar_pid)
        self.assertIsNone(launcher.poll())
        assert_sidecar_identity(sidecar_pid)

    def test_b_verified_restart_leaves_exactly_one_listener(self):
        port = free_port()
        first_launcher, first_pid, _ = start_launcher(port, self.tempdir)
        self.addCleanup(stop_launcher, first_launcher, first_pid)
        self.wait_for_owner(port, first_pid)

        second_launcher, second_pid, _ = start_launcher(port, self.tempdir)
        self.addCleanup(stop_launcher, second_launcher, second_pid)
        self.wait_for_owner(port, second_pid)

        self.assertEqual("", process_identity(first_pid)[0])
        self.assertTrue(wait_for(lambda: first_launcher.poll() is not None, timeout=10))
        self.assertEqual([second_pid], listener_pids(port))
        assert_sidecar_identity(second_pid)

    def test_c_unrelated_port_owner_is_left_alive(self):
        port = free_port()
        self.assertEqual([], listener_pids(port))
        code = (
            "import socket,time;"
            f"s=socket.socket(); s.bind(('127.0.0.1',{port})); s.listen(); "
            "time.sleep(30)"
        )
        unrelated = subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        self.addCleanup(
            lambda: (unrelated.terminate(), unrelated.wait(timeout=5))
            if unrelated.poll() is None
            else None
        )
        self.assertTrue(wait_for(lambda: len(listener_pids(port)) == 1, timeout=10))
        owner_pid = listener_pids(port)[0]
        owner_exe, owner_command = process_identity(owner_pid)
        self.assertNotEqual(str(AUDIO_PY).lower(), owner_exe.lower())
        self.assertNotIn(str(SIDECAR).lower(), owner_command.lower())
        self.addCleanup(
            lambda: run_ps(
                f"Stop-Process -Id {owner_pid} -Force -ErrorAction SilentlyContinue"
            )
        )

        result = run_ps(
            "& '{0}' -Port {1}".format(LAUNCHER, port), timeout=30
        )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("refusing to stop unrelated listener", result.stderr)
        self.assertNotEqual("", process_identity(owner_pid)[0])
        self.assertEqual([owner_pid], listener_pids(port))


if __name__ == "__main__":
    unittest.main()
