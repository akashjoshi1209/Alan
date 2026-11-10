"""Offline tests for YouTube OAuth and playlist operations."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from alan.tools.youtube_api import YouTubeDataAPI


class _Response:
    def __init__(self, body: dict, status: int = 200) -> None:
        self._body = body
        self.status_code = status
        self.ok = status < 400
        self.text = json.dumps(body)

    def json(self) -> dict:
        return self._body


class _StubRequests(mock.Mock):
    """The transport `_http()` returns: a Mock with a real RequestException.

    With youtube_api's transport lazy (module attribute reads ``None`` until
    first use), tests that used ``mock.patch("...youtube_api.requests.request")``
    would patch a ``None``. Swapping ``module.requests`` is the house pattern
    (see test_browser's ``_StubbedTransportCase``). RequestException is real so
    the ``except http.RequestException`` clauses catch what they expect.
    """

    def __init__(self, **calls) -> None:
        import requests as real

        super().__init__()
        self.RequestException = real.RequestException
        for name, value in calls.items():
            setattr(self, name, value)

    def __repr__(self) -> str:  # Mock repr says "<YouTubeDataAPITests.test...>"
        return "<_StubRequests>"


class YouTubeDataAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.token_path = Path(self.temp.name) / "oauth.json"
        self.api = YouTubeDataAPI("client-id", "client-secret", self.token_path)

    def use_transport(self, **calls) -> _StubRequests:
        import alan.tools.youtube_api as module

        stub = _StubRequests(**calls)
        original = module.requests
        module.requests = stub
        self.addCleanup(setattr, module, "requests", original)
        return stub

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_create_playlist_is_private_and_adds_each_track(self) -> None:
        self.api._access_token = mock.Mock(return_value="access-token")
        request = self.use_transport().request
        request.side_effect = [
            _Response({"id": "playlist-1", "snippet": {"title": "Alan mix"}}),
            _Response({"id": "item-1"}),
            _Response({"id": "item-2"}),
        ]
        result = self.api.create_private_playlist(
            "Alan mix", ["video-1", "video-2", "video-1"]
        )

        self.assertEqual(result["tracks_added"], 2)
        self.assertEqual(
            result["url"],
            "https://music.youtube.com/playlist?list=playlist-1",
        )
        create = request.call_args_list[0].kwargs
        self.assertEqual(create["params"], {"part": "snippet,status"})
        self.assertEqual(create["json"]["status"], {"privacyStatus": "private"})
        added = [
            call.kwargs["json"]["snippet"]["resourceId"]["videoId"]
            for call in request.call_args_list[1:]
        ]
        self.assertEqual(added, ["video-1", "video-2"])

    def test_partial_api_failure_reports_created_playlist_and_progress(self) -> None:
        self.api._access_token = mock.Mock(return_value="access-token")
        self.use_transport().request.side_effect = [
            _Response({"id": "playlist-1", "snippet": {"title": "Alan mix"}}),
            _Response({"error": {"message": "quota exceeded"}}, status=403),
        ]
        with self.assertRaisesRegex(
            RuntimeError, "playlist-1 was created, but only 0 of 1 tracks"
        ):
            self.api.create_private_playlist("Alan mix", ["video-1"])

    def test_expired_access_token_refreshes_and_persists_existing_refresh_token(self) -> None:
        self.token_path.write_text(
            json.dumps({
                "access_token": "expired",
                "refresh_token": "long-lived",
                "expires_at": time.time() - 10,
            }),
            encoding="utf-8",
        )
        post = self.use_transport().post
        post.return_value = _Response({"access_token": "fresh", "expires_in": 3600})
        self.assertEqual(self.api._access_token(), "fresh")

        self.assertEqual(post.call_args.kwargs["data"]["refresh_token"], "long-lived")
        saved = json.loads(self.token_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["refresh_token"], "long-lived")
        self.assertEqual(saved["access_token"], "fresh")

    def test_oauth_uses_loopback_state_and_pkce(self) -> None:
        callback_results: list[bytes] = []
        callback_threads: list[threading.Thread] = []

        def approve(url: str) -> bool:
            params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            self.assertEqual(params["code_challenge_method"], ["S256"])
            callback = params["redirect_uri"][0]
            callback_url = (
                f"{callback}?state={params['state'][0]}&code=auth-code"
            )

            def send_callback() -> None:
                with urllib.request.urlopen(callback_url, timeout=5) as response:
                    callback_results.append(response.read())

            thread = threading.Thread(target=send_callback, daemon=True)
            callback_threads.append(thread)
            thread.start()
            return True

        api = YouTubeDataAPI(
            "client-id", "client-secret", self.token_path, open_browser=approve
        )
        post = self.use_transport().post
        post.return_value = _Response({
            "access_token": "fresh",
            "refresh_token": "refresh",
            "expires_in": 3600,
        })
        token = api._authorize()

        self.assertEqual(token["access_token"], "fresh")
        callback_threads[0].join(timeout=5)
        self.assertIn(b"close this tab", callback_results[0])
        data = post.call_args.kwargs["data"]
        self.assertEqual(data["code"], "auth-code")
        self.assertEqual(data["grant_type"], "authorization_code")
        self.assertTrue(data["code_verifier"])
        self.assertTrue(data["redirect_uri"].startswith("http://127.0.0.1:"))


if __name__ == "__main__":
    unittest.main()
