from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from alan.config import Settings
from alan.tools.standard import StandardTools


class ExecutionDisabledTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tools = StandardTools(Settings(), execution=None)

    def test_filesystem_write_fails_closed_without_the_jail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "outside.txt"
            with self.assertRaisesRegex(PermissionError, "execution is disabled"):
                self.tools._write(str(target), "unexpected")
            self.assertFalse(target.exists())

    def test_filesystem_listing_fails_closed_without_the_jail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(PermissionError, "execution is disabled"):
                self.tools._list(tmp)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
