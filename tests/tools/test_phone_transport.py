"""Tests for the pinned, hidden-display Android phone transport.

Every subprocess is mocked: these tests prove command construction, safety
invariants and error mapping. They do *not* claim physical-device coverage.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from alan.tools.phone_transport import (
    PINNED_SERIAL,
    PhoneAdbMissing,
    PhoneCommandError,
    PhoneDisconnected,
    PhoneDisplay,
    PhoneDisplayNotFound,
    PhoneTimeout,
    PhoneTransport,
    PhoneUnauthorized,
)


# Minimal PNG with a valid IHDR so the transport can read real dimensions.
PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\x0d"      # IHDR chunk length = 13
    b"IHDR"
    b"\x00\x00\x02\xd0"      # width = 720
    b"\x00\x00\x05\x00"      # height = 1280
    b"\x08\x06\x00\x00\x00"  # bit depth, colour type, compression, filter, interlace
    b"\x00\x00\x00\x00"      # CRC (not validated here)
    b"fake-png-bytes"
)


def _proc(stdout: bytes = b"", stderr: bytes = b"", code: int = 0) -> MagicMock:
    proc = MagicMock()
    proc.communicate.return_value = (stdout, stderr)
    proc.returncode = code
    return proc


class PhoneTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.adb = Path(self.tmp.name) / "adb.exe"
        self.adb.write_bytes(b"fake adb")

    def make_transport(self, **kwargs: object) -> PhoneTransport:
        return PhoneTransport(adb_path=str(self.adb), **kwargs)

    # -- pinning and preflight -------------------------------------------

    def test_constructor_rejects_a_non_pinned_serial(self) -> None:
        with self.assertRaises(ValueError):
            PhoneTransport(adb_path=str(self.adb), serial="OTHER_SERIAL")

    def test_missing_adb_raises_structured_error(self) -> None:
        transport = PhoneTransport(adb_path=str(Path(self.tmp.name) / "missing.exe"))
        with self.assertRaises(PhoneAdbMissing) as ctx:
            transport.verify_device()
        self.assertEqual(ctx.exception.category, "adb_missing")

    def test_every_adb_call_targets_the_pinned_serial(self) -> None:
        transport = self.make_transport()
        responses = [
            _proc(b"device\n"),                 # get-state
            _proc((PINNED_SERIAL + "\n").encode()),  # get-serialno
            _proc(b"CPH1938\n"),                # getprop ro.product.model
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen", side_effect=responses) as popen:
            transport.verify_device()
        self.assertGreaterEqual(popen.call_count, 3)
        for call in popen.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[0], str(self.adb))
            self.assertEqual(argv[1:3], ["-s", PINNED_SERIAL])
            self.assertNotIn("shell=True", str(call.kwargs))
            self.assertIs(call.kwargs.get("shell"), False)

    def test_unauthorized_device_is_rejected(self) -> None:
        transport = self.make_transport()
        bad = _proc(b"", b"error: device unauthorized.\n", code=1)
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=bad):
            with self.assertRaises(PhoneUnauthorized) as ctx:
                transport.verify_device()
        self.assertEqual(ctx.exception.category, "unauthorized")

    def test_wrong_model_is_rejected(self) -> None:
        transport = self.make_transport()
        responses = [
            _proc(b"device\n"),
            _proc((PINNED_SERIAL + "\n").encode()),
            _proc(b"PIXEL\n"),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen", side_effect=responses):
            with self.assertRaises(PhoneCommandError) as ctx:
                transport.verify_device()
        self.assertEqual(ctx.exception.category, "device_mismatch")

    def test_offline_device_is_detected(self) -> None:
        transport = self.make_transport()
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b"offline\n")):
            with self.assertRaises(PhoneDisconnected) as ctx:
                transport.verify_device()
        self.assertEqual(ctx.exception.category, "disconnected")

    def test_timeout_kills_the_child_process(self) -> None:
        transport = self.make_transport(command_timeout=0.1)
        proc = _proc()
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["adb"], 0.1),
            (b"", b""),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=proc):
            with self.assertRaises(PhoneTimeout) as ctx:
                transport.verify_device()
        self.assertEqual(ctx.exception.category, "timeout")
        proc.kill.assert_called_once()

    # -- hidden display --------------------------------------------------

    def test_display_id_is_discovered_dynamically(self) -> None:
        transport = self.make_transport()
        dumpsys = (
            'DisplayDeviceInfo{"builtin", displayId 0, ...}\n'
            'DisplayInfo{"scrcpy", displayId 7, uniqueId "scrcpy7"}\n'
        )
        transport._ensure_connected = MagicMock()
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(dumpsys.encode())) as popen:
            display = transport.discover_display()
        self.assertEqual(display.id, 7)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[3:], ["shell", "dumpsys", "display"])

    def test_missing_virtual_display_fails_closed(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b'DisplayInfo{"Built-in Screen", displayId 0, ...}\n')):
            with self.assertRaises(PhoneDisplayNotFound) as ctx:
                transport.discover_display()
        self.assertEqual(ctx.exception.category, "display_missing")

    def test_ambiguous_virtual_display_fails_closed(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        dumpsys = (
            'DisplayInfo{"scrcpy", displayId 4, ...}\n'
            'DisplayInfo{"scrcpy", displayId 9, ...}\n'
        )
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(dumpsys.encode())):
            with self.assertRaises(PhoneDisplayNotFound) as ctx:
                transport.discover_display()
        self.assertEqual(ctx.exception.category, "display_ambiguous")

    # -- observation -----------------------------------------------------

    def test_screenshot_targets_only_the_hidden_display(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=7)
        out = Path(self.tmp.name) / "shot.png"
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(PNG)) as popen:
            result = transport.screenshot(out, correlation_id="obs-test-1")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[3:], ["exec-out", "screencap", "-p", "-d", "7"])
        self.assertEqual(out.read_bytes(), PNG)
        self.assertEqual(result["display_id"], 7)
        self.assertEqual(result["path"], str(out))
        self.assertEqual(result["bytes"], len(PNG))
        # Metadata: real dimensions from IHDR, UTC time, echoed correlation id.
        self.assertEqual(result["format"], "png")
        self.assertEqual(result["width"], 720)
        self.assertEqual(result["height"], 1280)
        self.assertTrue(result["captured_at"].endswith("+00:00"))
        self.assertEqual(result["correlation_id"], "obs-test-1")

    def test_screenshot_mints_correlation_id_when_not_supplied(self) -> None:
        transport = self.make_transport()
        transport.require_display = MagicMock(return_value=7)
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=_proc(PNG)):
            result = transport.screenshot(Path(self.tmp.name) / "minted.png")
        self.assertTrue(result["correlation_id"].startswith("obs_"))

    def test_screenshot_rejects_png_without_ihdr(self) -> None:
        transport = self.make_transport()
        transport.require_display = MagicMock(return_value=7)
        malformed = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dNOPE" + b"rest"
        with patch("alan.tools.phone_transport.subprocess.Popen", return_value=_proc(malformed)):
            with self.assertRaises(PhoneCommandError) as ctx:
                transport.screenshot(Path(self.tmp.name) / "no-ihdr.png")
        self.assertEqual(ctx.exception.category, "screenshot_invalid")

    def test_screenshot_rejects_pty_translated_png(self) -> None:
        # `adb shell` corrupts the 8-byte PNG signature on Windows. Fail closed
        # so a corrupt capture can never be handed to vision or stored as valid.
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=7)
        corrupt = b"\x89PNG\r\n\r\n\x1a\n" + b"rest"
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(corrupt)):
            with self.assertRaises(PhoneCommandError) as ctx:
                transport.screenshot(Path(self.tmp.name) / "bad.png")
        self.assertEqual(ctx.exception.category, "screenshot_invalid")

    def test_ui_tree_keeps_only_windows_on_the_hidden_display(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=9)
        dump = (
            "  Window #0 Window{aaa u0 HiddenApp}:\n"
            "    mDisplayId=9\n"
            "    mAttrs={(0,0)(1080x1920)}\n"
            "  Window #1 Window{bbb u0 PhysicalApp}:\n"
            "    mDisplayId=0\n"
            "    mAttrs={(0,0)(2340x1080)}\n"
        )
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(dump.encode())) as popen:
            result = transport.ui_tree(correlation_id="obs-tree-1")
        self.assertEqual(popen.call_args.args[0][3:],
                         ["shell", "dumpsys", "window", "windows"])
        self.assertEqual(result["kind"], "window_tree")
        self.assertEqual(result["display_id"], 9)
        self.assertEqual(len(result["windows"]), 1)
        self.assertIn("HiddenApp", result["windows"][0]["title"])
        self.assertTrue(result["captured_at"].endswith("+00:00"))
        self.assertEqual(result["correlation_id"], "obs-tree-1")

    def test_state_reports_metadata_for_one_observation_cycle(self) -> None:
        transport = self.make_transport()
        transport.verify_device = MagicMock(return_value={
            "serial": PINNED_SERIAL, "model": "CPH1938",
            "state": "device", "authorized": True,
        })
        dumpsys = (
            'DisplayDeviceInfo{"builtin", displayId 0, ...}\n'
            'DisplayInfo{"scrcpy", displayId 7, uniqueId "scrcpy7"}\n'
        )
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(dumpsys.encode())):
            result = transport.state(correlation_id="obs-state-1")
        self.assertEqual(result["display_id"], 7)
        self.assertEqual(result["hidden_display"], 7)
        self.assertTrue(result["captured_at"].endswith("+00:00"))
        self.assertEqual(result["correlation_id"], "obs-state-1")

    # -- input actions ---------------------------------------------------

    def test_tap_swipe_and_home_are_display_targeted(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=11)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc()) as popen:
            transport.tap(120, 340)
            transport.swipe(500, 900, 500, 200, 300)
            transport.home()
        commands = [call.args[0][3:] for call in popen.call_args_list]
        self.assertIn(["shell", "input", "-d", "11", "tap", "120", "340"], commands)
        self.assertIn(
            ["shell", "input", "-d", "11", "swipe", "500", "900", "500", "200", "300"],
            commands,
        )
        self.assertIn(["shell", "input", "-d", "11", "keyevent", "KEYCODE_HOME"], commands)

    def test_text_escapes_spaces_and_rejects_shell_metacharacters(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=5)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc()) as popen:
            transport.text("hello world")
        self.assertEqual(
            popen.call_args.args[0][3:],
            ["shell", "input", "-d", "5", "text", "hello%sworld"],
        )
        with patch("alan.tools.phone_transport.subprocess.Popen") as popen:
            with self.assertRaises(PhoneCommandError) as ctx:
                transport.text("hi; rm -rf /")
        self.assertEqual(ctx.exception.category, "invalid_argument")
        popen.assert_not_called()

    def test_key_uses_an_allowlist(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=3)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc()) as popen:
            transport.key("BACK")
        self.assertEqual(
            popen.call_args.args[0][3:],
            ["shell", "input", "-d", "3", "keyevent", "KEYCODE_BACK"],
        )
        with self.assertRaises(PhoneCommandError) as ctx:
            transport.key("rm -rf /")
        self.assertEqual(ctx.exception.category, "invalid_argument")

    def test_package_name_is_validated(self) -> None:
        transport = self.make_transport()
        with self.assertRaises(PhoneCommandError) as ctx:
            transport.open_app("com.evil;shutdown")
        self.assertEqual(ctx.exception.category, "invalid_argument")

    def test_open_app_resolves_and_launches_on_hidden_display(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=8)
        responses = [
            _proc(b"com.google.android.youtube/.app.HomeActivity\n"),
            _proc(b"Starting: Intent\n"),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   side_effect=responses) as popen:
            result = transport.open_app("com.google.android.youtube")
        commands = [call.args[0][3:] for call in popen.call_args_list]
        self.assertEqual(
            commands[0],
            ["shell", "cmd", "package", "resolve-activity", "--brief",
             "com.google.android.youtube"],
        )
        self.assertEqual(
            commands[1],
            ["shell", "am", "start", "--display", "8", "-n",
             "'com.google.android.youtube/.app.HomeActivity'"],
        )
        self.assertEqual(result["package"], "com.google.android.youtube")
        self.assertEqual(result["display_id"], 8)

    def test_open_app_ignores_resolve_activity_metadata_line(self) -> None:
        # Android 11 emits "priority=..." before the actual component line.
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=6)
        responses = [
            _proc(
                b"priority=0 preferredOrder=0 match=0x108000 specificIndex=-1\n"
                b"com.google.android.youtube/.app.honeycomb.Shell$HomeActivity\n"
            ),
            _proc(b"Starting: Intent\n"),
        ]
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   side_effect=responses) as popen:
            result = transport.open_app("com.google.android.youtube")
        self.assertEqual(
            popen.call_args_list[-1].args[0][3:],
            ["shell", "am", "start", "--display", "6", "-n",
             "'com.google.android.youtube/.app.honeycomb.Shell$HomeActivity'"],
        )
        self.assertEqual(result["display_id"], 6)

    def test_open_app_rejects_a_redirected_component(self) -> None:
        transport = self.make_transport()
        transport._ensure_connected = MagicMock()
        transport.require_display = MagicMock(return_value=6)
        with patch("alan.tools.phone_transport.subprocess.Popen",
                   return_value=_proc(b"com.evil.other/.Main\n")):
            with self.assertRaises(PhoneCommandError) as ctx:
                transport.open_app("com.google.android.youtube")
        self.assertEqual(ctx.exception.category, "app_not_found")

    # -- lifecycle -------------------------------------------------------

    def test_close_is_safe_and_repeatable(self) -> None:
        transport = self.make_transport()
        with patch.object(transport, "_close_processes") as close_procs:
            transport.close()
            transport.close()
        close_procs.assert_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
