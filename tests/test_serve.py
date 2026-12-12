"""Phase 5: the headless always-on surface (`alan serve`).

Dots / Grok Bot / Muse all keep working while no app is open. The honest copy
of that is: keep working while *the terminal is closed*. `alan serve` runs the
scheduler alone with no chat surface, stopping on Ctrl+C.

What is pinned here:

* with the scheduler disabled it is an explicit no-op, not a silent background;
* with the scheduler enabled it starts the loop;
* the serve command stops the loop and closes the runtime on the way out
  (source-level guard, same style as the doctor guards);
* there is no Telegram bridge or approval surface left to serve.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from alan import cli  # noqa: E402
from alan.assistant import Alan  # noqa: E402
from alan.config import load_settings  # noqa: E402
from alan.runtime import build_runtime  # noqa: E402


class ServeCommandTest(unittest.TestCase):
    def _runtime(self, *, scheduler_on):
        settings = load_settings()
        settings.scheduler.enabled = scheduler_on
        return build_runtime(settings, register_tools=False)

    def test_nothing_to_serve_is_an_explicit_exit(self) -> None:
        runtime = self._runtime(scheduler_on=False)
        alan = Alan(runtime=runtime)
        try:
            self.assertFalse(alan.start_scheduler())
        finally:
            alan.close()

    def test_starts_the_scheduler_when_enabled(self) -> None:
        runtime = self._runtime(scheduler_on=True)
        alan = Alan(runtime=runtime)
        try:
            self.assertTrue(alan.start_scheduler())
        finally:
            alan.stop_scheduler()
            alan.close()

    def test_there_is_no_telegram_bridge(self) -> None:
        self.assertFalse(hasattr(cli, "_start_always_on"))
        self.assertFalse(hasattr(Alan, "start_telegram"))
        self.assertFalse(hasattr(Alan, "stop_telegram"))


class ServeSourceGuardTest(unittest.TestCase):
    """Source-level, in the style of the doctor guards: the serve command must
    actually start the loop, name the nothing-to-serve path, and stop the loop
    in its finally block -- or the headless surface silently half-exists."""

    def setUp(self) -> None:
        self.cli_source = (
            Path(__file__).resolve().parents[1] / "src" / "alan" / "cli.py"
        ).read_text(encoding="utf-8")
        serve_body = self.cli_source.split("def serve(", 1)[1].split("\n\n\ndef ", 1)[0]
        self.serve_body = serve_body

    def test_start_and_stop_contract(self) -> None:
        self.assertIn("alan.start_scheduler()", self.serve_body)
        self.assertIn("alan.stop_scheduler()", self.serve_body)
        self.assertIn("alan.close()", self.serve_body)
        self.assertIn("finally:", self.serve_body)

    def test_nothing_to_serve_is_explicit(self) -> None:
        self.assertIn("nothing to serve", self.serve_body)
        self.assertIn("raise typer.Exit(code=1)", self.serve_body)

    def test_help_lists_the_seconds_knob(self) -> None:
        self.assertIn('"--seconds"', self.serve_body.replace("'", '"'))


if __name__ == "__main__":
    unittest.main()
