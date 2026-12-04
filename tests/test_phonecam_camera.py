"""PhoneCam HTTP camera source tests.

Alan reads PhoneCam snapshots directly from each phone, with OPPO preferring
a USB ADB tunnel and falling back to Wi-Fi. These tests cover URL group
normalisation, USB-first selection, fallback behaviour, side-by-side stitching,
failure handling, and configuration wiring.
"""

from __future__ import annotations

import io
import threading
import time
import unittest
from contextlib import nullcontext
from unittest import mock

import cv2
import numpy as np

from alan.camera.manager import CameraManager
from alan.config import Settings, _apply_tables


def _snapshot(color: tuple[int, int, int]) -> bytes:
    """Return a small solid-colour JPEG snapshot."""
    image = np.full((120, 160, 3), color, dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    return encoded.tobytes()


class PhoneCamHttpCameraTest(unittest.TestCase):
    def test_http_start_normalises_urls_and_reports_device(self) -> None:
        cam = CameraManager(http_polling=False)
        device = cam.start(
            urls=[" http://192.168.1.32:8080/stream ", "http://192.168.1.30:8080"],
            width=1280,
            height=720,
            fps=15.0,
        )

        self.assertTrue(cam.is_running())
        self.assertEqual(device.index, -1)
        self.assertEqual(device.name, "PhoneCam (2 streams)")
        self.assertEqual(
            device.path,
            "http://192.168.1.32:8080/snapshot, http://192.168.1.30:8080/snapshot",
        )
        cam.stop()
        self.assertFalse(cam.is_running())

    def test_two_phones_are_stitched_side_by_side(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://oppo/snapshot", "http://samsung/snapshot"])

        responses = [_snapshot((20, 20, 200)), _snapshot((220, 220, 20))]
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=responses
        ) as fetch:
            frame = cam.capture_frame()

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(frame.size, (320, 120))
        image = cv2.imdecode(
            np.frombuffer(frame.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR
        )
        self.assertIsNotNone(image)
        left = image[:, :160].mean()
        right = image[:, 160:].mean()
        self.assertGreater(right - left, 40)
        cam.stop()

    def test_single_failing_phone_raises_instead_of_black_frame(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://dead/snapshot"])
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=OSError("unreachable")
        ):
            with self.assertRaises(RuntimeError):
                cam.capture_frame()
        cam.stop()

    def test_one_dead_phone_does_not_hide_the_other(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://dead/snapshot", "http://live/snapshot"])
        with mock.patch.object(
            CameraManager,
            "_fetch_snapshot",
            side_effect=[OSError("unreachable"), _snapshot((30, 180, 30))],
        ):
            frame = cam.capture_frame()
        self.assertEqual(frame.size, (160, 120))
        cam.stop()

    def test_capture_reuses_a_fresh_cached_frame_without_network(self) -> None:
        """The preview path must not pay Wi-Fi wake latency per frame."""
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://oppo/snapshot"])
        image = np.full((120, 160, 3), (10, 20, 30), dtype=np.uint8)
        with cam._http_cache_lock:
            cam._http_cache["http://oppo/snapshot"] = (image, time.monotonic())
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=AssertionError("network")
        ):
            frame = cam.capture_frame()
        self.assertEqual(frame.size, (160, 120))
        cam.stop()

    def test_stale_cache_is_refetched_on_demand(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://oppo/snapshot"])
        image = np.full((120, 160, 3), (10, 20, 30), dtype=np.uint8)
        with cam._http_cache_lock:
            cam._http_cache["http://oppo/snapshot"] = (image, time.monotonic() - 10.0)
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", return_value=_snapshot((40, 50, 60))
        ) as fetch:
            frame = cam.capture_frame()
        fetch.assert_called_once_with("http://oppo/snapshot")
        self.assertEqual(frame.size, (160, 120))
        cam.stop()

    def test_failed_endpoint_is_not_retried_on_every_capture(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://dead/snapshot"])
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=OSError("unreachable")
        ) as fetch:
            with self.assertRaises(RuntimeError):
                cam.capture_frame()
            with self.assertRaises(RuntimeError):
                cam.capture_frame()
        self.assertEqual(fetch.call_count, 1)
        cam.stop()

    def test_single_phone_returns_cached_jpeg_without_reencoding(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://oppo/snapshot"])
        raw = _snapshot((10, 20, 30))
        image = np.full((120, 160, 3), (10, 20, 30), dtype=np.uint8)
        now = time.monotonic()
        with cam._http_cache_lock:
            cam._http_cache["http://oppo/snapshot"] = (image, now)
            cam._http_jpeg_cache["http://oppo/snapshot"] = (raw, (160, 120), now)
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=AssertionError("network")
        ), mock.patch.object(cv2, "imencode", side_effect=AssertionError("encode")):
            frame = cam.capture_frame()
        self.assertEqual(frame.jpeg, raw)
        self.assertEqual(frame.size, (160, 120))
        cam.stop()

    def test_stream_url_is_derived_from_snapshot_url(self) -> None:
        self.assertEqual(
            CameraManager._stream_url("http://oppo:8080/snapshot"),
            "http://oppo:8080/stream",
        )
        self.assertEqual(
            CameraManager._stream_url("http://oppo:8080/stream"),
            "http://oppo:8080/stream",
        )
        self.assertIsNone(CameraManager._stream_url("http://oppo:8080/status"))

    def test_mjpeg_stream_updates_the_frame_cache(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://oppo/snapshot"])
        jpeg = _snapshot((40, 50, 60))
        # urllib.urlopen() has already consumed the HTTP headers by the time
        # the response body is readable.
        payload = b"".join(
            [
                b"--frame\r\n",
                b"Content-Type: image/jpeg\r\n",
                f"Content-Length: {len(jpeg)}\r\n\r\n".encode(),
                jpeg,
                b"\r\n",
            ]
        )
        with mock.patch(
            "alan.camera.manager.urllib.request.urlopen",
            return_value=nullcontext(io.BytesIO(payload)),
        ):
            cam._consume_http_stream(
                "http://oppo/stream", "http://oppo/snapshot", threading.Event()
            )
        cached = cam._cached_http_jpeg("http://oppo/snapshot")
        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached[0], jpeg)
        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=AssertionError("network")
        ):
            frame = cam.capture_frame()
        self.assertEqual(frame.jpeg, jpeg)
        cam.stop()

    def test_background_poller_fills_cache(self) -> None:
        with mock.patch.object(
            CameraManager, "_consume_http_stream", return_value=False
        ), mock.patch.object(
            CameraManager, "_fetch_snapshot", return_value=_snapshot((15, 25, 35))
        ) as fetch:
            cam = CameraManager()
            cam.start(urls=["http://oppo/snapshot"])
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if cam._cached_http_frame("http://oppo/snapshot") is not None:
                    break
                time.sleep(0.01)
            self.assertIsNotNone(cam._cached_http_frame("http://oppo/snapshot"))
            before = fetch.call_count
            frame = cam.capture_frame()
            self.assertEqual(frame.size, (160, 120))
            self.assertEqual(fetch.call_count, before)
            cam.stop()

    def test_config_loads_phonecam_urls(self) -> None:
        settings = _apply_tables(
            Settings(), {"camera": {"urls": "http://one/snapshot, http://two/snapshot"}}
        )
        self.assertEqual(
            settings.camera.urls, "http://one/snapshot, http://two/snapshot"
        )

    def test_vision_tools_forwards_urls_to_vision_config(self) -> None:
        with mock.patch("alan.tools.vision.VisionEngine") as engine, mock.patch(
            "alan.tools.vision.CameraManager"
        ):
            from alan.tools.vision import VisionTools

            tools = VisionTools(
                mock.Mock(), mock.Mock(), camera_urls=("http://one/snapshot",)
            )
            snapshot = tools.health_snapshot()
        config = engine.call_args.kwargs["config"]
        self.assertEqual(config.camera_urls, ("http://one/snapshot",))
        self.assertEqual(snapshot["camera_urls"], ["http://one/snapshot"])

    def test_available_proves_a_phonecam_frame(self) -> None:
        with mock.patch("alan.tools.vision.VisionEngine"), mock.patch(
            "alan.tools.vision.CameraManager"
        ) as camera_cls:
            from alan.tools.vision import VisionTools

            tools = VisionTools(
                mock.Mock(), mock.Mock(), camera_urls=("http://one/snapshot",)
            )
            camera = camera_cls.return_value
            self.assertEqual(tools.available(), (True, "ready"))
            camera.capture_frame.assert_called_once_with()
            camera.stop.assert_called_once_with()

            camera.capture_frame.side_effect = RuntimeError("phone offline")
            ok, reason = tools.available()
            self.assertFalse(ok)
            self.assertIn("phone offline", reason)
            self.assertEqual(camera.stop.call_count, 2)

    def test_http_start_splits_fallback_groups(self) -> None:
        cam = CameraManager(http_polling=False)
        device = cam.start(
            urls=[
                " http://usb/snapshot | http://192.168.1.32:8080/snapshot ",
                "http://samsung:8080",
            ]
        )

        self.assertEqual(device.name, "PhoneCam (2 streams)")
        self.assertEqual(
            device.path,
            "http://usb/snapshot|http://192.168.1.32:8080/snapshot, "
            "http://samsung:8080/snapshot",
        )
        self.assertEqual(
            cam._http_groups,
            (
                ("http://usb/snapshot", "http://192.168.1.32:8080/snapshot"),
                ("http://samsung:8080/snapshot",),
            ),
        )
        cam.stop()

    def test_usb_candidate_wins_over_wifi_fallback(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://usb/snapshot|http://wifi/snapshot"])
        usb = np.full((120, 160, 3), (20, 20, 200), dtype=np.uint8)
        wifi = np.full((120, 160, 3), (20, 200, 20), dtype=np.uint8)
        with cam._http_cache_lock:
            cam._http_cache["http://usb/snapshot"] = (usb, time.monotonic())
            cam._http_cache["http://wifi/snapshot"] = (wifi, time.monotonic())

        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=AssertionError("network")
        ):
            frame = cam.capture_frame()

        image = cv2.imdecode(
            np.frombuffer(frame.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR
        )
        self.assertGreater(image[:, :, 0].mean(), image[:, :, 1].mean())
        cam.stop()

    def test_fallback_is_used_when_usb_has_no_fresh_frame(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://usb/snapshot|http://wifi/snapshot"])
        usb = np.full((120, 160, 3), (20, 20, 200), dtype=np.uint8)
        wifi = np.full((120, 160, 3), (20, 200, 20), dtype=np.uint8)
        with cam._http_cache_lock:
            cam._http_cache["http://usb/snapshot"] = (usb, time.monotonic() - 10.0)
            cam._http_cache["http://wifi/snapshot"] = (wifi, time.monotonic())

        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=OSError("usb offline")
        ):
            frame = cam.capture_frame()

        image = cv2.imdecode(
            np.frombuffer(frame.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR
        )
        self.assertGreater(image[:, :, 1].mean(), image[:, :, 0].mean())
        cam.stop()

    def test_fallback_group_produces_only_one_frame(self) -> None:
        cam = CameraManager(http_polling=False)
        cam.start(urls=["http://usb/snapshot|http://wifi/snapshot"])
        usb = np.full((120, 160, 3), (20, 20, 200), dtype=np.uint8)
        wifi = np.full((120, 160, 3), (20, 200, 20), dtype=np.uint8)
        with cam._http_cache_lock:
            cam._http_cache["http://usb/snapshot"] = (usb, time.monotonic())
            cam._http_cache["http://wifi/snapshot"] = (wifi, time.monotonic())

        with mock.patch.object(
            CameraManager, "_fetch_snapshot", side_effect=AssertionError("network")
        ) as fetch:
            frame = cam.capture_frame()

        fetch.assert_not_called()
        self.assertEqual(frame.size, (160, 120))
        cam.stop()

    def test_config_loads_phonecam_url_groups(self) -> None:
        urls = (
            "http://127.0.0.1:18080/snapshot|"
            "http://192.168.1.32:8080/snapshot, "
            "http://192.168.1.30:8080/snapshot"
        )
        settings = _apply_tables(Settings(), {"camera": {"urls": urls}})
        self.assertEqual(settings.camera.urls, urls)


if __name__ == "__main__":
    unittest.main()
