"""Phase 4 Iriun/webcam integration source tests.

These tests are mocked and never open a real camera or contact a model
provider. They verify the narrow integration contract added for Phase 4:
configuration propagation, camera-enabled gating, and deterministic release
of the injected camera manager on runtime shutdown.
"""

from __future__ import annotations

import unittest
from unittest import mock

from alan.camera.manager import CameraManager
from alan.config import Settings
from alan.tools.vision import VisionTools


class VisionToolsConfigurationTest(unittest.TestCase):
    def test_min_sample_gap_is_passed_to_vision_engine(self) -> None:
        tools = VisionTools(mock.Mock(), mock.Mock(), min_sample_gap_seconds=9.5)
        try:
            self.assertEqual(tools._vision.config.min_sample_gap_seconds, 9.5)
        finally:
            tools.close()

    def test_close_releases_injected_camera_even_when_engine_does_not_own_it(self) -> None:
        tools = VisionTools(mock.Mock(), mock.Mock())
        with mock.patch.object(tools._vision, "stop") as stop, mock.patch.object(
            tools._camera, "close"
        ) as close:
            tools.close()
        stop.assert_called_once_with()
        close.assert_called_once_with()


class RuntimeVisionWiringTest(unittest.TestCase):
    def test_camera_disabled_prevents_vision_tool_registration(self) -> None:
        from alan.runtime import build_runtime

        settings = Settings()
        settings.vision.enabled = True
        settings.camera.enabled = False
        runtime = build_runtime(settings, register_tools=True)
        try:
            names = {spec.name for spec in runtime.registry.specs()}
            self.assertIsNone(runtime.vision)
            self.assertFalse(any(name.startswith("camera.") for name in names))
            self.assertFalse(any(name.startswith("vision.") for name in names))
        finally:
            runtime.close()

    def test_runtime_propagates_gap_and_closes_camera(self) -> None:
        from alan.runtime import build_runtime

        settings = Settings()
        settings.vision.enabled = True
        settings.camera.enabled = True
        settings.vision.min_sample_gap_seconds = 7.25
        with mock.patch.object(CameraManager, "close") as close:
            runtime = build_runtime(settings, register_tools=True)
            try:
                names = {spec.name for spec in runtime.registry.specs()}
                self.assertIsNotNone(runtime.vision)
                self.assertIn("camera.capture_frame", names)
                self.assertEqual(
                    runtime.vision._vision.config.min_sample_gap_seconds, 7.25
                )
                close.assert_not_called()
                runtime.close()
                close.assert_called_once_with()
            finally:
                runtime.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
