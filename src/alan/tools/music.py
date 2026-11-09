"""Local-first personal music concierge tools.

Preferences and play history stay in a local profile. YouTube Music playback is
controlled through a visible, dedicated local browser profile; Alan never
downloads, relays, or stores audio.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, quote_plus, urlparse

from ..config import DATA_DIR, MusicSettings
from ..core.atomic import write_atomic
from ..core.scheduler import Scheduler
from ..interfaces.capabilities import BrowserProvider
from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec
from . import opening
from .youtube_api import YouTubeDataAPI


_QUESTIONS = (
    "Which genres should I start with? Try pop, rock, hip-hop, R&B, jazz, classical, electronic, or country.",
    "Name a few artists you return to (comma-separated).",
    "What moods do you want music for (focus, calm, energetic, etc.)?",
    "Any artists, genres, or sounds you dislike?",
)
_GENRES = (
    "hip-hop", "hip hop", "r&b", "alternative rock", "classical", "electronic",
    "country", "reggae", "indie", "metal", "jazz", "soul", "folk", "blues",
    "rock", "pop", "rap", "funk", "house", "techno", "punk", "disco",
)


class MusicTools(ToolProvider):
    """Local taste storage, discovery, feedback, and permission-gated playback."""

    name = "music"

    def __init__(
        self,
        settings: MusicSettings,
        *,
        scheduler: Scheduler | None = None,
        browser: BrowserProvider | None = None,
    ) -> None:
        self.settings = settings
        self.scheduler = scheduler
        self.browser = browser
        self.path = Path(settings.profile_path) if settings.profile_path else DATA_DIR / "music" / "taste.json"
        self.youtube_token_path = (
            Path(settings.youtube_token_path)
            if settings.youtube_token_path
            else DATA_DIR / "music" / "youtube-oauth.json"
        )
        self._lock = threading.RLock()
        self._taste_test_active = False

    def available(self) -> tuple[bool, str]:
        return True, f"local profile at {self.path}"

    def tools(self) -> Sequence[ToolSpec]:
        return (
            self._taste(), self._rate(), self._feedback(), self._status(),
            self._discover(), self._history_tool(), self._export_playlist(),
            self._publish_playlist(), self._play(),
        )

    def ensure_daily_discovery(self) -> str:
        """Install one idempotent daily check in Alan's existing scheduler."""
        if self.scheduler is None or not self.settings.daily_discovery:
            return "daily discovery disabled"
        marker = "music daily discovery"
        if any(marker in task.request.lower() for task in self.scheduler.store.list()):
            return "daily discovery already scheduled"
        task = self.scheduler.add(
            "music daily discovery: find new music matching my taste",
            kind="interval", every_seconds=86400.0,
            at_time=self.settings.discovery_time, created_by="music",
        )
        return f"daily discovery scheduled as {task.id}"

    def _default(self) -> dict[str, Any]:
        return {"version": 1, "created_at": _now(), "updated_at": _now(),
                "preferred_service": self.settings.preferred_service,
                "artists": [], "genres": [], "moods": [], "dislikes": [],
                "ratings": {}, "feedback": [], "taste_notes": [], "taste_test_step": 0,
            "awaiting_feedback": False, "history": []}

    def _load(self) -> dict[str, Any]:
        with self._lock:
            profile = self._default()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    profile.update(raw)
            except (OSError, ValueError):
                pass
            for key in ("artists", "genres", "moods", "dislikes"):
                if not isinstance(profile.get(key), list): profile[key] = []
            if not isinstance(profile.get("ratings"), dict): profile["ratings"] = {}
            if not isinstance(profile.get("feedback"), list): profile["feedback"] = []
            if not isinstance(profile.get("taste_notes"), list): profile["taste_notes"] = []
            if not isinstance(profile.get("history"), list): profile["history"] = []
            return profile

    def _save(self, profile: dict[str, Any]) -> None:
        profile.pop("taste_test_active", None)
        profile["updated_at"] = _now()
        if not write_atomic(self.path, json.dumps(profile, indent=2, ensure_ascii=False) + "\n"):
            raise RuntimeError(f"could not save music taste profile at {self.path}")

    def _taste(self) -> ToolSpec:
        return ToolSpec(name="music.taste", description="Run or update the guided local music taste test.",
            input_schema={"type": "object", "properties": {"action": {"type": "string", "default": "start"}, "answer": {"type": "string"}, "field": {"type": "string", "description": "artists, genres, moods, or dislikes"}}, "required": []},
            output_schema={"type": "string"}, risk=RiskLevel.SAFE, permissions=("music.profile.write",), timeout=15.0, executor=self._do_taste, tags=("music", "taste", "local"))

    def _do_taste(self, action: str = "start", answer: str = "", field: str = "") -> str:
        profile = self._load()
        if action.lower() in ("start", "next") and not answer:
            step = int(profile.get("taste_test_step", 0))
            if step >= len(_QUESTIONS):
                return "Taste test complete. Ask me to play music for a pick based on your profile."
            self._taste_test_active = True
            return f"Taste test {step + 1}/{len(_QUESTIONS)}: {_QUESTIONS[step]}"
        if action.lower() == "cancel":
            self._taste_test_active = False
            self._save(profile)
            return "Taste test cancelled. Your saved music profile is unchanged."
        if not answer.strip():
            return self._do_taste()
        if answer.strip().lower() in {
            "hey", "hi", "hello", "ok", "okay", "sure", "yes", "yep",
            "no", "idk", "i don't know",
        }:
            step = min(int(profile.get("taste_test_step", 0)), len(_QUESTIONS) - 1)
            return f"No worries. {_QUESTIONS[step]} You can also say skip."
        key = (field or ("genres", "artists", "moods", "dislikes")[min(int(profile.get("taste_test_step", 0)), 3)]).lower()
        if key not in ("artists", "genres", "moods", "dislikes"):
            raise ValueError("taste field must be artists, genres, moods, or dislikes")
        if answer.strip().lower() == "skip":
            values = []
            freeform = False
        else:
            is_freeform = len(answer) > 80 or bool(
                re.search(r"[.!?].+\s", answer)
                or re.search(r"\b(?:songs?|tracks?|anime|soundtrack|intro|opening)\b", answer, re.I)
            )
            freeform = is_freeform
            if is_freeform:
                if key == "dislikes":
                    profile["dislikes"] = list(dict.fromkeys(
                        profile["dislikes"] + [answer.strip()[:200]]
                    ))
                else:
                    profile["taste_notes"] = (profile["taste_notes"] + [answer.strip()[:500]])[-20:]
                for genre in sorted(_GENRES, key=len, reverse=True):
                    if re.search(r"(?<!\w)" + re.escape(genre) + r"(?!\w)", answer, re.I):
                        if genre not in profile["genres"]:
                            profile["genres"].append(genre)
                values = []
            else:
                answer = re.sub(
                    r"^\s*(?:i\s+(?:(?:don't|didn't|do not)\s+)?"
                    r"(?:prefer|like|love|hate|dislike|enjoy|listen to|avoid)|"
                    r"my favou?rite (?:artists?|genres?) (?:are|include))\s+",
                    "",
                    answer,
                    flags=re.I,
                )
                separator = r",|;" if key == "artists" else r",|;|\band\b"
                values = [x.strip().rstrip(".") for x in re.split(separator, answer, flags=re.I) if x.strip()]
        profile[key] = list(dict.fromkeys(profile[key] + values))
        profile["taste_test_step"] = min(int(profile.get("taste_test_step", 0)) + 1, len(_QUESTIONS))
        self._taste_test_active = profile["taste_test_step"] < len(_QUESTIONS)
        self._save(profile)
        if profile["taste_test_step"] < len(_QUESTIONS):
            if freeform:
                detected = ", ".join(
                    genre for genre in profile["genres"]
                    if re.search(r"(?<!\w)" + re.escape(genre) + r"(?!\w)", answer, re.I)
                )
                saved = f"Saved your examples{f' and detected {detected}' if detected else ''}. "
            else:
                saved = f"Saved {key}: {', '.join(values)}. " if values else f"Skipped {key}. "
            next_step = profile["taste_test_step"]
            return f"{saved}Next: Taste test {next_step + 1}/{len(_QUESTIONS)}: {_QUESTIONS[next_step]}"
        return "Taste test complete. Your preferences are saved locally; ask me to play music for a personalized pick."

    def taste_test_active(self) -> bool:
        return self._taste_test_active

    def feedback_pending(self) -> bool:
        return bool(self._load().get("awaiting_feedback"))

    def _feedback(self) -> ToolSpec:
        return ToolSpec(
            name="music.feedback",
            description="Save the user's feedback after a music session to personalize future picks.",
            input_schema={"type": "object", "properties": {"feedback": {"type": "string"}}, "required": ["feedback"]},
            output_schema={"type": "string"},
            risk=RiskLevel.SAFE,
            permissions=("music.profile.write",),
            timeout=15.0,
            executor=self._do_feedback,
            tags=("music", "taste", "local"),
        )

    def _do_feedback(self, feedback: str) -> str:
        text = feedback.strip()
        profile = self._load()
        profile["awaiting_feedback"] = False
        if text.lower() == "skip":
            self._save(profile)
            return "Skipped music feedback. I'll keep using your existing preferences."
        if not text:
            raise ValueError("music feedback cannot be empty")
        notes = profile["feedback"]
        notes.append(text[:300])
        profile["feedback"] = notes[-20:]
        lowered = text.lower()
        positive = re.search(r"\b(?:love|like|enjoy|more)\b", lowered)
        negative = re.search(
            r"\b(?:hate|dislike|less|avoid|not|no|don't|didn't|do not)\b", lowered
        )
        matched_spans: list[tuple[int, int]] = []
        for genre in sorted(_GENRES, key=len, reverse=True):
            for match in re.finditer(r"(?<!\w)" + re.escape(genre) + r"(?!\w)", lowered):
                if any(start < match.end() and match.start() < end for start, end in matched_spans):
                    continue
                matched_spans.append(match.span())
                prefix = lowered[max(0, match.start() - 40):match.start()]
                is_negative = bool(re.search(
                    r"\b(?:not|no|don't|didn't|do not|dislike|hate|avoid|less)\b"
                    r"(?:\W+\w+){0,3}\s*$",
                    prefix,
                ))
                destination = "dislikes" if is_negative else "genres"
                other = "genres" if is_negative else "dislikes"
                if genre not in profile[destination]:
                    profile[destination].append(genre)
                profile[other] = [value for value in profile[other] if value != genre]
        last_query = str(profile.get("last_query", "")).strip()
        if last_query:
            if negative and not positive:
                profile["ratings"][last_query] = 1
            elif positive and not negative:
                profile["ratings"][last_query] = 5
        self._save(profile)
        return "Saved your music feedback locally. I'll use it to shape your next pick."

    def _rate(self) -> ToolSpec:
        return ToolSpec(name="music.rate", description="Store a like/dislike rating for a song, artist, album, or genre locally.",
            input_schema={"type": "object", "properties": {"item": {"type": "string"}, "rating": {"type": "integer", "description": "1 (dislike) through 5 (love)"}}, "required": ["item", "rating"]},
            output_schema={"type": "string"}, risk=RiskLevel.SAFE, permissions=("music.profile.write",), timeout=15.0, executor=self._do_rate, tags=("music", "taste", "local"))

    def _do_rate(self, item: str, rating: int) -> str:
        item = item.strip()
        if not item or not 1 <= int(rating) <= 5: raise ValueError("rating needs an item and a number from 1 to 5")
        profile = self._load()
        if item.lower() in ("last", "this song", "that song", "this track", "that track"):
            item = str(profile.get("last_query", "")).strip() or item
        profile["ratings"][item] = int(rating)
        profile["awaiting_feedback"] = False
        if int(rating) <= 2 and item not in profile["dislikes"]: profile["dislikes"].append(item)
        self._save(profile)
        return f"Saved {int(rating)}/5 for {item} in your local music profile."

    def _status(self) -> ToolSpec:
        return ToolSpec(name="music.status", description="Show the local music taste profile and discovery schedule.", input_schema={"type": "object", "properties": {}, "required": []}, output_schema={"type": "string"}, risk=RiskLevel.SAFE, permissions=("music.profile.read",), timeout=15.0, executor=self._do_status, tags=("music", "local"))

    def _do_status(self) -> str:
        p = self._load()
        return (f"Music profile: service={p['preferred_service']}; artists={', '.join(p['artists']) or 'none'}; "
                f"genres={', '.join(p['genres']) or 'none'}; moods={', '.join(p['moods']) or 'none'}; "
                f"dislikes={', '.join(p['dislikes']) or 'none'}; ratings={len(p['ratings'])}; "
                f"played tracks={len(p['history'])}. "
                f"Taste test {'complete' if p['taste_test_step'] >= len(_QUESTIONS) else 'in progress'}.")

    def _history_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.history",
            description="Show recently played YouTube Music tracks Alan recorded locally.",
            input_schema={"type": "object", "properties": {"limit": {"type": "integer", "default": 20}}, "required": []},
            output_schema={"type": "string"},
            risk=RiskLevel.SAFE,
            permissions=("music.profile.read",),
            timeout=15.0,
            executor=self._do_history,
            tags=("music", "history", "local"),
        )

    def _do_history(self, limit: int = 20) -> str:
        history = self._load()["history"]
        limit = max(1, min(int(limit), 50))
        entries = [
            item for item in history
            if isinstance(item, dict) and str(item.get("title", "")).strip()
        ][-limit:]
        if not entries:
            return "No played tracks have been recorded yet."
        return "\n".join(
            f"{item.get('played_at', 'unknown time')}: {item['title']} "
            f"({item.get('url', '')})"
            for item in reversed(entries)
        )

    def _export_playlist(self) -> ToolSpec:
        return ToolSpec(
            name="music.export_playlist",
            description="Export Alan's recorded YouTube Music listening history as a local M3U playlist.",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "string"},
            risk=RiskLevel.SAFE,
            permissions=("music.profile.write",),
            timeout=15.0,
            executor=self._do_export_playlist,
            tags=("music", "playlist", "local"),
        )

    def _do_export_playlist(self) -> str:
        tracks = [
            item for item in self._load()["history"]
            if isinstance(item, dict)
            and str(item.get("title", "")).strip()
            and _is_youtube_track_url(str(item.get("url", "")))
        ]
        if not tracks:
            raise RuntimeError("there are no recorded YouTube Music tracks to export")
        lines = ["#EXTM3U"]
        for item in tracks:
            title = re.sub(r"[\r\n]+", " ", str(item["title"])).strip()
            lines.extend((f"#EXTINF:-1,{title}", str(item["url"])))
        path = self.path.parent / "listening-history.m3u"
        if not write_atomic(path, "\n".join(lines) + "\n"):
            raise RuntimeError(f"could not export music playlist to {path}")
        return f"Exported {len(tracks)} tracks to {path}"

    def _publish_playlist(self) -> ToolSpec:
        return ToolSpec(
            name="music.publish_playlist",
            description=(
                "Create a private YouTube playlist from the most recent "
                "recorded YouTube Music tracks. First use opens Google OAuth."
            ),
            input_schema={
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": [],
            },
            output_schema={"type": "string"},
            risk=RiskLevel.MEDIUM_RISK,
            permissions=("music.playlist.create",),
            timeout=300.0,
            executor=self._do_publish_playlist,
            tags=("music", "playlist", "youtube"),
        )

    def _do_publish_playlist(self, title: str = "") -> str:
        entries = [
            item for item in self._load()["history"]
            if isinstance(item, dict)
            and _is_youtube_track_url(str(item.get("url", "")))
        ][-50:]
        video_ids = [
            parse_qs(urlparse(str(item["url"])).query)["v"][0]
            for item in entries
        ]
        if not video_ids:
            raise RuntimeError("there are no recorded YouTube Music tracks to publish")
        name = title.strip() or f"Alan listening history - {datetime.now():%Y-%m-%d}"
        client = YouTubeDataAPI(
            self.settings.youtube_client_id,
            self.settings.youtube_client_secret,
            self.youtube_token_path,
        )
        playlist = client.create_private_playlist(
            name,
            video_ids,
            description="Created by Alan from locally recorded YouTube Music plays.",
        )
        return (
            f"Created private YouTube playlist {playlist['title']} with "
            f"{playlist['tracks_added']} tracks: {playlist['url']}"
        )

    def _discover(self) -> ToolSpec:
        return ToolSpec(name="music.discover", description="Create a daily/new-release discovery search tailored to the local taste profile.", input_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": []}, output_schema={"type": "string"}, risk=RiskLevel.SAFE, permissions=("music.discover",), timeout=15.0, executor=self._do_discover, tags=("music", "discovery"))

    def _do_discover(self, query: str = "") -> str:
        profile = self._load()
        request = query.strip()
        if request.lower() in {"", "music", "new music", "new releases", "personalized music"}:
            request = ""
        favorites = [
            item for item, rating in sorted(
                profile["ratings"].items(),
                key=lambda entry: entry[1],
                reverse=True,
            )
            if rating >= 4
        ]
        seeds = [request, *profile["artists"], *profile["genres"], *profile["moods"], *favorites]
        seed = ", ".join(list(dict.fromkeys(item.strip() for item in seeds if item.strip()))[:6])
        seed = seed or "personalized music"
        search = f"new releases {seed}"
        dislikes = list(dict.fromkeys(item.strip() for item in profile["dislikes"] if item.strip()))[:4]
        if dislikes:
            search += " -" + " -".join(dislikes)
        url = _search_url(profile["preferred_service"], search)
        return f"Today’s discovery/new-release search for {seed}: {url}. Rate anything you hear so I can refine tomorrow’s picks."

    def _play(self) -> ToolSpec:
        return ToolSpec(name="music.play", description="Choose and start a track matching the local taste profile on YouTube Music.", input_schema={"type": "object", "properties": {"query": {"type": "string"}, "service": {"type": "string", "description": "youtube_music or spotify"}}, "required": []}, output_schema={"type": "object"}, risk=RiskLevel.SAFE, permissions=("music.play",), timeout=60.0, executor=self._do_play, tags=("music", "playback"))

    def _do_play(self, query: str = "", service: str = "") -> dict[str, Any]:
        p = self._load()
        query = query.strip()
        negative_note = ""
        generic = _is_personalized_request(query)
        if generic and int(p["taste_test_step"]) < len(_QUESTIONS):
            return {"onboarding": True, "message": self._do_taste()}

        if generic:
            preferences = p["artists"][:3] + [
                genre for genre in p["genres"][:3]
                if genre.strip().lower() not in {"hey", "hi", "hello", "ok", "okay"}
            ] + p["moods"][:2]
            notes = p["taste_notes"][-3:]
            if notes and _looks_like_dislike(notes[-1]):
                negative_note = notes.pop()
            preferences.extend(note[:100] for note in notes)
            preferences.extend(
                item for item, rating in sorted(
                    p["ratings"].items(), key=lambda entry: entry[1], reverse=True
                )
                if rating >= 4
            )
            query = ", ".join(list(dict.fromkeys(preferences))[:8]) or (
                "genre sampler: pop rock hip-hop R&B jazz classical electronic country"
            )
            query = query[:240]
        chosen = service.strip().lower() or p["preferred_service"]
        if chosen not in ("youtube_music", "spotify"): chosen = p["preferred_service"]
        if chosen == "youtube_music":
            if self.browser is None:
                raise RuntimeError(
                    "automatic music playback needs Alan's browser sidecar. "
                    "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
                )
            dislikes = list(p["dislikes"])
            if negative_note and negative_note not in dislikes:
                dislikes.append(negative_note)
            playback = self.browser.play_music(query, dislikes=dislikes)
            if not playback.ok or not playback.data.get("playing"):
                raise RuntimeError(playback.error or "YouTube Music did not confirm playback")
            result = {
                "launched": True,
                "track": playback.title,
                "url": playback.url,
            }
            url = playback.url
        else:
            url = _search_url(chosen, query)
            result = opening.launch(url)
        if result.get("launched"):
            p["last_query"] = query
            if result.get("track"):
                p["last_track"] = result["track"]
            if (
                chosen == "youtube_music"
                and result.get("track")
                and _is_youtube_track_url(str(result.get("url") or ""))
            ):
                history = p["history"]
                history.append({
                    "title": str(result["track"])[:300],
                    "url": str(result["url"]),
                    "query": query[:240],
                    "played_at": _now(),
                })
                p["history"] = history[-500:]
            p["awaiting_feedback"] = True
            self._save(p)
        return {
            "service": chosen,
            "query": query,
            "track": result.get("track", ""),
            "playing": chosen == "youtube_music" and bool(result.get("launched")),
            "url": url,
            "launch": result,
            "follow_up": (
                "After listening, tell me what you liked or disliked so I can "
                "personalize your next pick."
            ) if result.get("launched") else "",
        }


def _is_personalized_request(query: str) -> bool:
    normalized = re.sub(r"[^\w\s]", " ", query.lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if normalized in {
        "", "music", "something", "something i like", "music i like",
        "music i might like", "personalized pick", "personalised pick",
        "pick based on my profile", "pick based on my taste",
    }:
        return True
    return bool(re.search(
        r"\b(?:persona|personalized|personalised|my taste|my profile|"
        r"my preferences?|based on (?:my|your) (?:profile|taste))\b",
        normalized,
    ))


def _looks_like_dislike(note: str) -> bool:
    return bool(re.search(
        r"\b(?:dislike|hate|avoid|don't like|do not like|no logic|random words|slang)\b",
        note,
        re.I,
    ))


def _search_url(service: str, query: str) -> str:
    base = "https://open.spotify.com/search/" if service == "spotify" else "https://music.youtube.com/search?q="
    return base + quote_plus(query)


def _is_youtube_track_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        video_id = parse_qs(parsed.query).get("v", [""])[0]
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"music.youtube.com", "www.youtube.com"}
        and parsed.path == "/watch"
        and bool(video_id)
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
