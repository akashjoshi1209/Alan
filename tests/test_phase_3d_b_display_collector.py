"""Root-level discovery entry point for the Phase 3D-B mocked test suite.

The tests themselves live in ``tests/tools/test_phone_display_collector.py``
alongside the other phone-boundary tests. They operate on mocked JSON only; no
device, ADB, install, build, setting, permission, or display interaction occurs.
"""

from __future__ import annotations

from tests.tools.test_phone_display_collector import DisplayCollectorValidationTests

__all__ = ["DisplayCollectorValidationTests"]
