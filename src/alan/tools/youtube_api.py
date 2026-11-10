"""Small OAuth and playlist client for YouTube Data API v3."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from ..core.atomic import write_atomic


_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_API_URL = "https://www.googleapis.com/youtube/v3"
_SCOPE = "https://www.googleapis.com/auth/youtube"


#: The ``requests`` module, imported on first use. A module-level name that
#: starts as ``None`` (rather than a bare ``import`` inside :meth:`_http`) so
#: the import stays lazy *and* the transport stays swappable: tests replace
#: ``module.requests`` with a stub, which only works if the client reads the
#: attribute rather than re-importing. Same reason and same shape as
#: :mod:`alan.tools.browser.sidecar` -- ``requests`` drags urllib3 and
#: http.client in (~170 ms measured here), and :mod:`alan.tools.music`
#: imports this module from ``music.py``, which the runtime builds eagerly,
#: so a module-level import made every desktop start pay for a YouTube
#: client it was not using.
requests = None


def _http():
    """The ``requests`` module, imported on first use."""
    global requests
    if requests is None:
        import requests as _requests

        requests = _requests
    return requests


class YouTubeDataAPI:
    """Create private YouTube playlists using a local Desktop OAuth client."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        token_path: Path,
        *,
        open_browser=webbrowser.open,
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.token_path = Path(token_path)
        self.open_browser = open_browser

    def create_private_playlist(
        self, title: str, video_ids: list[str], description: str = ""
    ) -> dict[str, Any]:
        if not self.client_id or not self.client_secret:
            raise RuntimeError(
                "YouTube playlist creation needs ALAN_YOUTUBE_CLIENT_ID and "
                "ALAN_YOUTUBE_CLIENT_SECRET from a Google OAuth Desktop app."
            )
        if not title.strip():
            raise ValueError("playlist title cannot be empty")
        unique_ids = list(dict.fromkeys(video_ids))
        if not unique_ids:
            raise ValueError("playlist needs at least one YouTube video ID")
        if len(unique_ids) > 50:
            raise ValueError("a single playlist export is limited to 50 tracks")

        token = self._access_token()
        playlist = self._api(
            "POST",
            "/playlists",
            token,
            params={"part": "snippet,status"},
            body={
                "snippet": {
                    "title": title.strip()[:150],
                    "description": description[:5000],
                },
                "status": {"privacyStatus": "private"},
            },
        )
        playlist_id = str(playlist.get("id") or "")
        if not playlist_id:
            raise RuntimeError("YouTube created no playlist ID in its response")

        added = 0
        try:
            for video_id in unique_ids:
                self._api(
                    "POST",
                    "/playlistItems",
                    token,
                    params={"part": "snippet"},
                    body={
                        "snippet": {
                            "playlistId": playlist_id,
                            "resourceId": {
                                "kind": "youtube#video",
                                "videoId": video_id,
                            },
                        }
                    },
                )
                added += 1
        except RuntimeError as exc:
            raise RuntimeError(
                f"playlist {playlist_id} was created, but only {added} of "
                f"{len(unique_ids)} tracks were added: {exc}"
            ) from exc

        return {
            "id": playlist_id,
            "title": str(playlist.get("snippet", {}).get("title") or title),
            "url": f"https://music.youtube.com/playlist?list={playlist_id}",
            "tracks_added": added,
        }

    def _access_token(self) -> str:
        token = self._read_token()
        if token and float(token.get("expires_at", 0)) > time.time() + 60:
            access = str(token.get("access_token") or "")
            if access:
                return access
        if token and token.get("refresh_token"):
            refreshed = self._token_request({
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": str(token["refresh_token"]),
                "grant_type": "refresh_token",
            })
            refreshed.setdefault("refresh_token", token["refresh_token"])
            self._save_token(refreshed)
            return self._require_access_token(refreshed)
        fresh = self._authorize()
        self._save_token(fresh)
        return self._require_access_token(fresh)

    def _authorize(self) -> dict[str, Any]:
        state = secrets.token_urlsafe(24)
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()
        result: dict[str, str] = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                if parsed.path != "/oauth2callback":
                    self.send_error(404)
                    return
                if query.get("state", [""])[0] != state:
                    result["error"] = "OAuth state validation failed"
                    self.send_error(400, result["error"])
                    return
                result["code"] = query.get("code", [""])[0]
                result["error"] = query.get("error", [""])[0]
                self.send_response(200 if result["code"] else 400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"Alan is connected to YouTube. You can close this tab."
                    if result["code"]
                    else b"YouTube authorization was not completed."
                )

            def log_message(self, _format: str, *_args: object) -> None:
                return

        with HTTPServer(("127.0.0.1", 0), CallbackHandler) as server:
            server.timeout = 180
            redirect_uri = f"http://127.0.0.1:{server.server_port}/oauth2callback"
            params = {
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": _SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
            auth_url = f"{_AUTH_URL}?{urllib.parse.urlencode(params)}"
            if not self.open_browser(auth_url):
                raise RuntimeError(
                    "could not open Google's consent page; check the desktop "
                    "browser and try again"
                )
            server.handle_request()

        if result.get("error"):
            raise RuntimeError(f"YouTube authorization failed: {result['error']}")
        code = result.get("code", "")
        if not code:
            raise RuntimeError(
                "YouTube authorization timed out after 180 seconds; try again"
            )
        return self._token_request({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        })

    def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        http = _http()
        try:
            response = http.post(_TOKEN_URL, data=data, timeout=20)
        except http.RequestException as exc:
            raise RuntimeError(f"YouTube OAuth request failed: {exc}") from exc
        body = self._response_json(response, "YouTube OAuth")
        if "expires_in" in body:
            body["expires_at"] = time.time() + float(body["expires_in"])
        return body

    def _api(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: dict[str, str],
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        http = _http()
        try:
            response = http.request(
                method,
                f"{_API_URL}{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
        except http.RequestException as exc:
            raise RuntimeError(f"YouTube API request failed: {exc}") from exc
        return self._response_json(response, "YouTube API")

    @staticmethod
    def _response_json(response, operation: str) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise RuntimeError(f"{operation} returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise RuntimeError(f"{operation} returned an unexpected response")
        if not response.ok:
            error = body.get("error", {})
            message = error.get("message", response.text[:300]) if isinstance(error, dict) else response.text[:300]
            raise RuntimeError(f"{operation} failed ({response.status_code}): {message}")
        return body

    def _read_token(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.token_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"could not read YouTube OAuth token file {self.token_path}: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise RuntimeError(f"YouTube OAuth token file is invalid: {self.token_path}")
        return raw

    def _save_token(self, token: dict[str, Any]) -> None:
        if not write_atomic(
            self.token_path,
            json.dumps(token, indent=2) + "\n",
        ):
            raise RuntimeError(
                f"could not save YouTube OAuth token file {self.token_path}"
            )

    @staticmethod
    def _require_access_token(token: dict[str, Any]) -> str:
        access = str(token.get("access_token") or "")
        if not access:
            raise RuntimeError("YouTube OAuth returned no access token")
        return access


__all__ = ["YouTubeDataAPI"]
