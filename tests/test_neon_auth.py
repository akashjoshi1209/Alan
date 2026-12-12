"""Per-launch auth, DNS-rebinding and cross-origin guards for the neon server."""

from __future__ import annotations

import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from alan.desktop.neon_server import (
    MAX_REQUEST_BODY,
    TOKEN_HEADER,
    NeonHandler,
    _host_name,
    _loopback_host,
    _origin_matches,
    start_server,
)


class _FakeAlan:
    class _Runtime:
        @staticmethod
        def status():
            return {"ok": True}

    runtime = _Runtime()


class HelperFunctionsTest(unittest.TestCase):
    def test_host_name_strips_port_and_ipv6_brackets(self):
        self.assertEqual(_host_name("127.0.0.1:8000"), "127.0.0.1")
        self.assertEqual(_host_name("[::1]:8000"), "::1")
        self.assertEqual(_host_name("LOCALHOST"), "localhost")

    def test_loopback_host(self):
        self.assertTrue(_loopback_host("127.0.0.1:9000"))
        self.assertTrue(_loopback_host("localhost:9000"))
        self.assertFalse(_loopback_host("192.168.0.10:9000"))
        self.assertFalse(_loopback_host("evil.example"))

    def test_origin_must_name_this_port(self):
        self.assertTrue(_origin_matches("http://127.0.0.1:5000", "", 5000))
        self.assertTrue(_origin_matches("http://localhost:5000", "localhost:5000", 5000))
        self.assertFalse(_origin_matches("http://127.0.0.1:5001", "", 5000))
        self.assertFalse(_origin_matches("http://evil.example:5000", "", 5000))
        self.assertFalse(_origin_matches("null", "", 5000))
        self.assertFalse(_origin_matches("", "", 5000))


class NeonAuthTest(unittest.TestCase):
    def setUp(self):
        # start_server installs the handler class's ``alan`` itself, so the
        # fake has to be handed to it rather than patched beforehand.
        self.server, self.port = start_server(_FakeAlan(), port=0)
        self.addCleanup(self._close_server)
        self.token = self.server.alan_token

    def _close_server(self):
        self.server.shutdown()
        self.server.server_close()

    def _request(self, method, path, *, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            merged = {"Connection": "close", **(headers or {})}
            conn.request(method, path, body=body, headers=merged)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_start_server_always_installs_a_token(self):
        self.assertTrue(self.token)

    def test_status_liveness_probe_needs_no_token(self):
        # The wake listener is a separate process with no way to learn the
        # per-launch token; it must be able to see that the desktop is up.
        status, _, body = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"ok": True})

    def test_tokenless_status_hides_runtime_details(self):
        class _RichAlan:
            class _Runtime:
                @staticmethod
                def status():
                    return {"ok": True, "models": {"private": "detail"}}

            runtime = _Runtime()

        with mock.patch.object(NeonHandler, "alan", _RichAlan()):
            _, _, body = self._request("GET", "/api/status")
        self.assertEqual(json.loads(body.decode("utf-8")), {"ok": True})

    def test_status_with_token_returns_runtime_details(self):
        class _RichAlan:
            class _Runtime:
                @staticmethod
                def status():
                    return {"ok": True, "models": {"private": "detail"}}

            runtime = _Runtime()

        with mock.patch.object(NeonHandler, "alan", _RichAlan()):
            _, _, body = self._request(
                "GET", "/api/status", headers={TOKEN_HEADER: self.token}
            )
        self.assertEqual(
            json.loads(body.decode("utf-8")),
            {"ok": True, "models": {"private": "detail"}},
        )

    def test_protected_api_without_token_is_rejected(self):
        status, _, _ = self._request("GET", "/api/tools")
        self.assertEqual(status, 403)

    def test_chat_without_token_is_rejected(self):
        status, _, _ = self._request(
            "POST", "/api/chat", body=json.dumps({"message": "hi"}),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)

    def test_protected_api_with_wrong_token_is_rejected(self):
        status, _, _ = self._request(
            "GET", "/api/tools", headers={TOKEN_HEADER: self.token + "x"}
        )
        self.assertEqual(status, 403)

    def test_protected_api_with_token_is_allowed(self):
        status, _, _ = self._request(
            "GET", "/api/tools", headers={TOKEN_HEADER: self.token}
        )
        self.assertNotEqual(status, 403)

    def test_api_with_token_is_allowed(self):
        status, _, body = self._request(
            "GET", "/api/status", headers={TOKEN_HEADER: self.token}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), {"ok": True})

    def test_foreign_host_is_rejected_even_with_token(self):
        status, _, _ = self._request(
            "GET", "/api/status",
            headers={TOKEN_HEADER: self.token, "Host": "evil.example"},
        )
        self.assertEqual(status, 403)

    def test_foreign_origin_is_rejected(self):
        status, _, _ = self._request(
            "GET", "/api/status",
            headers={TOKEN_HEADER: self.token, "Origin": "http://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_same_origin_is_allowed(self):
        status, _, _ = self._request(
            "GET", "/api/status",
            headers={
                TOKEN_HEADER: self.token,
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 200)

    def test_oversized_body_is_rejected_before_reading(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/api/chat")
            conn.putheader(TOKEN_HEADER, self.token)
            conn.putheader("Content-Length", str(MAX_REQUEST_BODY + 1))
            conn.putheader("Connection", "close")
            conn.endheaders()
            response = conn.getresponse()
            self.assertEqual(response.status, 413)
            response.read()
        finally:
            conn.close()

    def test_served_page_embeds_the_token(self):
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn(
            f"window.__ALAN_TOKEN__ = {json.dumps(self.token)}", text
        )
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")

    def test_security_headers_are_present_on_api_responses(self):
        _, headers, _ = self._request(
            "GET", "/api/status", headers={TOKEN_HEADER: self.token}
        )
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))

    def test_static_files_do_not_require_the_token(self):
        # The page must load before it can learn its token.
        status, _, _ = self._request("GET", "/")
        self.assertEqual(status, 200)


class EmbeddedServerTest(unittest.TestCase):
    """A server built directly around the handler (tests, embeddings) has no
    token attribute, so API checks fall back to Host/Origin only. Production
    always goes through ``start_server``, which installs one."""

    def test_api_is_allowed_when_no_token_was_installed(self):
        with mock.patch.object(NeonHandler, "alan", _FakeAlan()):
            server = ThreadingHTTPServer(("127.0.0.1", 0), NeonHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=5
                )
                try:
                    conn.request(
                        "GET", "/api/status", headers={"Connection": "close"}
                    )
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
