from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from alan.models.manager import pull


class ModelDownloadUrlTests(unittest.TestCase):
    def test_pull_rejects_non_http_schemes_before_creating_the_models_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            models_dir = Path(tmp) / "models"
            with self.assertRaisesRegex(ValueError, "http\\(s\\)"):
                pull("file:///C:/private.gguf", models_dir_override=models_dir)

            self.assertFalse(models_dir.exists())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
