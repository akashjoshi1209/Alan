"""The desktop approval path: a UI decides, the worker thread waits.

With ``auto_confirm`` off every approval-gated tool needs a human answer on a
surface that lives in another thread. The three desktop windows each marshal
differently (Qt worker -> main-thread dialog, Tk worker -> root loop, neon
HTTP thread -> web UI over the approval bridge), but the contract they all
must satisfy is one thing: *nobody answering is never read as a yes*, and a
UI answer reaches the blocked worker.
"""
from __future__ import annotations

import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

import alan.desktop.neon_server as neon_server
from alan.desktop.approvals import ApprovalBridge
from alan.desktop.neon_server import NeonHandler
from alan.interfaces.types import RiskLevel


class _Request:
    """The sliver of PermissionRequest the bridge reads."""

    def __init__(self, capability="shell.execute"):
        self.capability = capability
        self.risk = RiskLevel.MEDIUM_RISK
        self.reason = "runs a command"

    def redacted(self):
        return {"reason": self.reason, "arguments": {"cmd": "ping"}}


class _InTestBridge:
    """Context that swaps APPROVAL_BRIDGE and restores it afterwards."""

    def __init__(self, bridge):
        self.bridge = bridge

    def __enter__(self):
        self._prior = neon_server.APPROVAL_BRIDGE
        neon_server.APPROVAL_BRIDGE = self.bridge
        return self

    def __exit__(self, *_exc):
        neon_server.APPROVAL_BRIDGE = self._prior
        return False

    def wait_for_pending(self, thread, timeout=5.0):
        pending = []
        for _ in range(100):
            pending = self.bridge.pending()
            if pending:
                return pending
            thread.join(0.05)
            if not thread.is_alive():
                break
        return pending


class ApprovalBridgeTest(unittest.TestCase):
    def test_confirm_blocks_until_approved(self):
        harness = _InTestBridge(ApprovalBridge(timeout=5.0))
        answer = []
        thread = threading.Thread(
            target=lambda: answer.append(harness.bridge.confirm(_Request()))
        )
        thread.start()
        try:
            with harness:
                pending = harness.wait_for_pending(thread)
            self.assertTrue(pending, "the worker must expose a pending request")
            self.assertEqual(pending[0]["capability"], "shell.execute")
            self.assertEqual(pending[0]["risk"], "MEDIUM_RISK")
            self.assertEqual(pending[0]["arguments"], {"cmd": "ping"})
            self.assertIn("runs a command", pending[0]["reason"])
            self.assertTrue(harness.bridge.decide(pending[0]["id"], True))
            thread.join(5.0)
            self.assertEqual(answer, [True], "approval must reach the worker")
        finally:
            if thread.is_alive():
                thread.join(5.0)
        self.assertEqual(harness.bridge.pending(), [])

    def test_a_rejected_request_denies_the_worker(self):
        harness = _InTestBridge(ApprovalBridge(timeout=5.0))
        answer = []
        thread = threading.Thread(
            target=lambda: answer.append(harness.bridge.confirm(_Request()))
        )
        thread.start()
        try:
            with harness:
                pending = harness.wait_for_pending(thread)
            self.assertTrue(pending)
            self.assertTrue(harness.bridge.decide(pending[0]["id"], False))
            thread.join(5.0)
            self.assertEqual(answer, [False])
        finally:
            if thread.is_alive():
                thread.join(5.0)
        self.assertEqual(harness.bridge.pending(), [], "rejection empties the bar")

    def test_an_unanswered_request_expires_denied(self):
        bridge = ApprovalBridge(timeout=0.05)
        answer = []
        thread = threading.Thread(target=lambda: answer.append(bridge.confirm(_Request())))
        thread.start()
        thread.join(5.0)
        self.assertEqual(answer, [False], "silence is not consent")
        self.assertEqual(bridge.pending(), [], "the expired request must be gone")

    def test_deciding_a_gone_id_is_not_an_error(self):
        self.assertFalse(ApprovalBridge().decide(9999, True))


class ApprovalsEndpointTest(unittest.TestCase):
    """The neon web UI approves through the HTTP endpoints."""

    def test_roundtrip_over_http(self):
        harness = _InTestBridge(ApprovalBridge(timeout=10.0))
        answer = []
        thread = threading.Thread(
            target=lambda: answer.append(harness.bridge.confirm(_Request()))
        )
        thread.start()
        server = ThreadingHTTPServer(("127.0.0.1", 0), NeonHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        try:
            with harness:
                server_thread.start()
                # List
                pending = harness.wait_for_pending(thread)
                self.assertTrue(pending)
                with urlopen(
                    f"http://127.0.0.1:{server.server_port}/api/approvals",
                    timeout=5,
                ) as response:
                    listed = json.loads(response.read().decode("utf-8"))
                self.assertEqual(len(listed["pending"]), 1)
                self.assertEqual(listed["pending"][0]["capability"], "shell.execute")
                # Approve
                request = Request(
                    f"http://127.0.0.1:{server.server_port}"
                    f"/api/approvals/{listed['pending'][0]['id']}",
                    data=json.dumps({"approve": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(request, timeout=5) as response:
                    decided = json.loads(response.read().decode("utf-8"))
                thread.join(10.0)
                self.assertTrue(decided["ok"])
                self.assertEqual(answer, [True])
        finally:
            if thread.is_alive():
                thread.join(10.0)
            server.shutdown()
            server.server_close()
        self.assertEqual(harness.bridge.pending(), [])

    def test_decision_endpoint_reports_an_already_resolved_id(self):
        harness = _InTestBridge(ApprovalBridge(timeout=0.2))
        server = ThreadingHTTPServer(("127.0.0.1", 0), NeonHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        try:
            with harness:
                server_thread.start()
                request = Request(
                    f"http://127.0.0.1:{server.server_port}/api/approvals/12345",
                    data=json.dumps({"approve": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(request, timeout=5) as response:
                    decided = json.loads(response.read().decode("utf-8"))
                self.assertFalse(decided["ok"])
                self.assertIn("already resolved", decided["message"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
