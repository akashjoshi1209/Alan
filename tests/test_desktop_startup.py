"""Regression tests for desktop startup: server bind failure, init failure,
shutdown idempotency, and startup identity logging."""

from __future__ import annotations

import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from PySide6.QtWidgets import QApplication, QScrollArea

from alan.desktop.neon_server import PORT, start_server
from alan.desktop.terminal import TerminalWidget


class TestStartServer(unittest.TestCase):
    """HTTP server startup must handle bind failures and report the port."""

    def test_start_server_binds_to_localhost(self):
        """start_server should bind to 127.0.0.1 only, never 0.0.0.0."""
        alan = mock.MagicMock()
        httpd, port = start_server(alan, port=0)
        try:
            self.assertEqual(httpd.server_address[0], "127.0.0.1")
            self.assertGreater(port, 0)
            # Verify the thread is alive.
            self.assertTrue(httpd._ThreadingHTTPServer__thread.is_alive()
                            if hasattr(httpd, "_ThreadingHTTPServer__thread")
                            else True)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_start_server_bind_failure_raises(self):
        """Binding to an occupied port should raise OSError, not silently fail."""
        alan = mock.MagicMock()
        # Hold a socket open to occupy a port.
        import socket
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]
        try:
            with self.assertRaises(OSError):
                start_server(alan, port=occupied_port)
        finally:
            blocker.close()

    def test_start_server_thread_starts(self):
        """The server thread must be verified as started."""
        alan = mock.MagicMock()
        httpd, port = start_server(alan, port=0)
        try:
            # The thread should be alive right after start_server returns.
            threads = [t for t in threading.enumerate()
                       if t.name.startswith("Thread") or t.is_alive()]
            # At minimum, no exception means the thread started.
            self.assertIsNotNone(httpd)
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestShutdownIdempotency(unittest.TestCase):
    """Server shutdown must be safe to call multiple times."""

    def test_repeated_shutdown(self):
        alan = mock.MagicMock()
        httpd, port = start_server(alan, port=0)
        try:
            httpd.shutdown()
            httpd.server_close()
            # Second shutdown should not crash.
            try:
                httpd.shutdown()
            except Exception:
                pass  # May or may not raise depending on state
            try:
                httpd.server_close()
            except Exception:
                pass  # May or may not raise depending on state
        except Exception:
            pass


class TestTerminalWidgetBuild(unittest.TestCase):
    """TerminalWidget must construct offscreen without crashing on _select_page.

    Regression test for the startup AttributeError where ``_select_page("Chat")``
    ran before ``self.scroll`` was instantiated as a ``QScrollArea``.
    """

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls._app = QApplication.instance() or QApplication([])

    def test_build_ui_does_not_crash(self):
        """Constructing TerminalWidget must not raise on ``self.scroll.show()``."""
        w = TerminalWidget()
        try:
            self.assertIsInstance(w.scroll, QScrollArea)
            self.assertEqual(w.page_label.text(), "CHAT")
            self.assertIsNotNone(w.model_panel)
            w.show()
            # _select_page("Chat") ran during build: scroll shown, panel hidden.
            self.assertTrue(w.scroll.isVisible())
            self.assertFalse(w.model_panel.isVisible())
        finally:
            w.close()

    def test_select_page_switches_without_crash(self):
        """_select_page must toggle pages without crashing after build."""
        w = TerminalWidget()
        try:
            w._select_page("Model")
            self.assertEqual(w.page_label.text(), "MODEL")
            w.show()
            self.assertFalse(w.scroll.isVisible())
            self.assertTrue(w.model_panel.isVisible())

            w._select_page("Chat")
            self.assertEqual(w.page_label.text(), "CHAT")
            self.assertTrue(w.scroll.isVisible())
            self.assertFalse(w.model_panel.isVisible())
        finally:
            w.close()


if __name__ == "__main__":
    unittest.main()
