"""Local-first personal music concierge tools.

Preferences and play history stay in a local profile. YouTube Music playback is
controlled through a visible, dedicated local browser profile; Alan never
downloads, relays, or stores audio.

A music *session* is a loop: play a track from the local taste profile, watch
the player through the browser sidecar's ``/music_state`` endpoint, and when a
track ends advance to the next one without waiting on the user. A short review
prompt is left after each track -- answering it is optional, silence means
"keep playing in the same order" -- and explicit like/dislike shapes the queue
and a soft-avoid ledger (dislikes expire after a few days instead of lasting
forever).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, quote_plus, urlparse

from ..config import DATA_DIR, MusicSettings
from ..core.atomic import write_atomic
from ..core.scheduler import Scheduler
from ..interfaces.capabilities import BrowserProvider, BrowserResult
from ..interfaces.tools import ToolProvider
from ..interfaces.types import RiskLevel, ToolSpec
from . import opening
from .youtube_api import YouTubeDataAPI

user32 = ctypes.WinDLL("user32", use_last_error=True)

# Virtual key codes for media control
_VK_MEDIA_NEXT_TRACK = 0xB0
_VK_MEDIA_PREV_TRACK = 0xB1
_VK_MEDIA_STOP = 0xB2
_VK_MEDIA_PLAY_PAUSE = 0xB3

_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT(ctypes.Structure):
    class _I(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT)]

    _fields_ = [("type", wintypes.DWORD), ("_i", _I)]


def _send_keys(vks: Sequence[int]) -> None:
    """Press and release a sequence of virtual keys (a hotkey or single key)."""
    extra = ctypes.c_ulong(0)
    n = len(vks)
    inputs = (_INPUT * (2 * n))()
    for i, vk in enumerate(vks):
        inputs[2 * i].type = _INPUT_KEYBOARD
        inputs[2 * i]._i.ki = _KEYBDINPUT(vk, 0, 0, 0, ctypes.byref(extra))
        inputs[2 * i + 1].type = _INPUT_KEYBOARD
        inputs[2 * i + 1]._i.ki = _KEYBDINPUT(
            vk, 0, _KEYEVENTF_KEYUP, 0, ctypes.byref(extra)
        )
    user32.SendInput(2 * n, ctypes.byref(inputs), ctypes.sizeof(_INPUT))


def _media_command(action: str) -> bool:
    """Send a media key to the foreground window.

    Sends media play/pause, next, previous, or stop key to whatever window
    has focus. Works with YouTube Music's player controls without needing
    to search for a new track.
    """
    vk_map = {
        "next": _VK_MEDIA_NEXT_TRACK,
        "previous": _VK_MEDIA_PREV_TRACK,
        "stop": _VK_MEDIA_STOP,
        "play-pause": _VK_MEDIA_PLAY_PAUSE,
    }
    vk = vk_map.get(action)
    if vk is None:
        return False
    try:
        _send_keys([vk])
        return True
    except Exception:  # noqa: BLE001
        return False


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

#: A soft-avoided item (explicitly skipped in a session) is retried after this
#: many days; only rejections on separate days promote it to permanent dislikes.
_SOFT_AVOID_DAYS = 3
#: The background poller checks /music_state this often while a session plays.
_POLL_INTERVAL = 3.0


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
        # -- music session state -----------------------------------------
        self._session: dict[str, Any] | None = None
        self._poller: threading.Thread | None = None
        self._poller_stop = threading.Event()
        self._queue: list[dict[str, str]] = []
        self._queue_index = 0

    def available(self) -> tuple[bool, str]:
        return True, f"local profile at {self.path}"

    def tools(self) -> Sequence[ToolSpec]:
        return (
            self._taste(), self._rate(), self._feedback(), self._status(),
            self._discover(), self._history_tool(), self._export_playlist(),
            self._publish_playlist(), self._play(),
            self._next_track_tool(), self._previous_track_tool(),
            self._skip_tool(), self._pause_tool(), self._stop_tool(),
            self._queue_tool(),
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

    # -- music session ---------------------------------------------------------

    def _migrate_profile(self, profile: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Repair taste-profile artifacts from earlier versions.

        Returns (profile, changed). Repairs:

        * ``"hey"`` leaked into genres as a junk entry.
        * One rating key used to lump several artists into a single comma
          separated string; split it into per-artist ratings.
        """
        changed = False
        genres = profile.get("genres", [])
        if "hey" in genres:
            profile["genres"] = [g for g in genres if g.strip().lower() not in {"hey", "hi", "hello", "ok", "okay"}]
            changed = True
        ratings = profile.get("ratings", {})
        new_ratings: dict[str, int] = {}
        for key, value in ratings.items():
            parts = [p.strip() for p in key.split(",") if p.strip()]
            if len(parts) > 1:
                changed = True
                rating = int(value) if isinstance(value, (int, float)) else 5
                for part in parts:
                    new_ratings[part] = rating
            else:
                new_ratings[key] = value
        if changed:
            profile["ratings"] = new_ratings
        profile.setdefault("soft_avoid", {})
        profile.setdefault("session_mood", None)
        profile.setdefault("pending_review", None)
        return profile, changed

    def _session_active(self) -> bool:
        with self._lock:
            return self._session is not None

    def _session_state(self, profile: dict[str, Any] | None = None) -> dict[str, Any]:
        """Snapshot of the current music session for the desktop/chat surface."""
        with self._lock:
            if self._session is None:
                return {"active": False, "pending_review": None}
            state = dict(self._session)
            state["queue_remaining"] = max(0, len(self._queue) - self._queue_index - 1)
            state["current_track"] = self._session.get("current_track")
            state["pending_review"] = (
                (profile or {}).get("pending_review")
                or self._session.get("pending_review")
            )
            return state

    def session_state(self) -> dict[str, Any]:
        """Public snapshot of the current music session (for the orchestrator/desktop)."""
        with self._lock:
            profile = self._load()
            return self._session_state(profile)

    def _build_queue(self, profile: dict[str, Any]) -> list[dict[str, str]]:
        """Build a queue that plays what the user likes first.

        Seeds are ordered by rating: highly-rated artists/genres lead the
        queue so the first tracks played are known favorites. Permanently
        disliked items are excluded entirely. Taste notes are used as their
        own targeted seeds instead of being mashed into one broad query.
        """
        ratings = profile.get("ratings", {}) or {}
        dislikes = [
            d.strip().lower() for d in profile.get("dislikes", []) if d.strip()
        ]

        def _score(item: str) -> int:
            """Higher rating sorts first; disliked items sort last (dropped)."""
            key = item.strip().lower()
            if key in dislikes:
                return -1
            return int(ratings.get(item, 0) or 0)

        artists = [
            a for a in profile.get("artists", [])
            if a.strip() and a.strip().lower() not in dislikes
        ]
        genres = [
            g for g in profile.get("genres", [])
            if g.strip() and g.strip().lower() not in dislikes
        ]
        moods = [m for m in profile.get("moods", []) if m.strip()]
        taste_notes = [
            n for n in profile.get("taste_notes", []) if n.strip()
        ]
        session_mood = profile.get("session_mood") or (moods[0] if moods else "")

        # Sort by rating so known favorites play first.
        artists.sort(key=_score, reverse=True)
        genres.sort(key=_score, reverse=True)

        seeds: list[str] = []
        # First seed: top-rated artists + genres + mood only -- no mashing of
        # everything into one broad query that returns random results.
        if artists or genres or moods:
            first = " ".join(
                x
                for x in (
                    ", ".join(artists[:2]),
                    ", ".join(genres[:2]),
                    session_mood,
                )
                if x
            )
            seeds.append(first)
        # Each remaining artist and genre gets its own targeted seed, in
        # rating order, so the queue plays one favorite at a time.
        for a in artists[2:]:
            seeds.append(a)
        for g in genres[2:]:
            seeds.append(g)
        # Taste notes as individual seeds (the user's own words).
        for note in taste_notes[:4]:
            if note not in seeds:
                seeds.append(note)
        # Rotating combos for discovery after the favorites are exhausted.
        rounds = max(len(artists), len(genres), len(moods), 1)
        for i in range(rounds):
            a = artists[i % len(artists)] if artists else ""
            g = genres[i % len(genres)] if genres else ""
            m = moods[i % len(moods)] if moods else ""
            combo = " ".join(x for x in (a, g, m, session_mood) if x)
            if combo and combo not in seeds:
                seeds.append(combo)
        if not seeds:
            seeds = ["personalized music"]

        soft_avoid = profile.get("soft_avoid", {})
        queue: list[dict[str, str]] = []
        for seed in seeds[:12]:
            query = seed
            # Apply soft-avoided terms as negative search terms so they don't
            # come up within the window.
            if soft_avoid:
                avoid_terms = [
                    item for item, meta in soft_avoid.items()
                    if isinstance(meta, dict)
                    and _days_since(meta.get("last_rejected")) < _SOFT_AVOID_DAYS
                ]
                if avoid_terms:
                    query += " -" + " -".join(avoid_terms[:4])
            queue.append({
                "title": seed,
                "url": "",
                "artist": "",
                "genre": "",
                "mood": session_mood,
                "query": query[:240],
            })
        return queue

    def _start_session(self, query: str, profile: dict[str, Any]) -> dict[str, Any]:
        """Begin a music session: build the queue, start the poller, play track 1.

        When ``query`` is a specific song request (not a generic "play music"),
        that track is played first, then the rest of the taste-based queue
        follows. When ``query`` is empty/generic, the queue starts from the
        top-rated taste match.
        """
        with self._lock:
            self._stop_session_locked()
            self._queue = self._build_queue(profile)
            # Resume from where we left off across sessions instead of always
            # starting at track 1. Wrap around if we've reached the end.
            saved_index = int(profile.get("last_queue_index", 0))
            self._queue_index = saved_index % len(self._queue) if self._queue else 0
            self._session = {
                "active": True,
                "started_at": _now(),
                "current_track": None,
                "track_started_at": None,
                "pending_review": None,
                "plays": 0,
                "likes": 0,
                "skips": 0,
            }
            profile["session_mood"] = (profile.get("moods") or [""])[0] or ""
            self._save(profile)

        self._poller_stop.clear()
        self._poller = threading.Thread(target=self._poller_loop, daemon=True)
        self._poller.start()

        # Play the first track now (outside the lock; play_music may block).
        if query and not _is_personalized_request(query):
            # Specific song requested: play it immediately, then continue queue.
            return self._play_specific(query, profile)
        return self._play_next_track(profile)

    def _play_specific(self, query: str, profile: dict[str, Any]) -> dict[str, Any]:
        """Play a specific song request immediately, then continue the queue."""
        if self.browser is None:
            raise RuntimeError(
                "automatic music playback needs Alan's browser sidecar. "
                "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
            )
        dislikes = list(
            dict.fromkeys(
                d for d in profile.get("dislikes", []) if d.strip()
            )
        )[:4]
        try:
            playback = self.browser.play_music(query, dislikes=dislikes)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._session["current_track"] = None
                self._save(profile)
            return {"active": False, "error": f"playback failed: {exc}"}

        if not playback.ok or not playback.data.get("playing"):
            with self._lock:
                self._session["current_track"] = None
                self._save(profile)
            return {"active": False, "error": playback.error or "YouTube Music did not confirm playback"}

        title = str(playback.title or query)
        url = str(playback.url or "")
        with self._lock:
            self._session["current_track"] = {
                "title": title,
                "url": url,
                "query": query,
                "started_at": _now(),
            }
            self._session["pending_review"] = None
            profile = self._load()
            history = profile.get("history", [])
            history.append({
                "title": title[:300],
                "url": url,
                "query": query[:240],
                "played_at": _now(),
                "reviewed": False,
            })
            profile["history"] = history[-500:]
            profile["awaiting_feedback"] = True
            self._save(profile)

        return {
            "active": True, "playing": True, "track": title, "url": url,
            "query": query, "service": "youtube_music",
            "follow_up": (
                "Playing your requested track. "
                "When it ends I'll continue with the queue. "
                "Tell me what you thought, or say nothing and I'll keep going."
            ),
        }

    def _stop_session_locked(self) -> None:
        """Stop the background poller. Caller must hold self._lock."""
        self._poller_stop.set()
        if self._poller is not None and self._poller.is_alive():
            self._poller.join(timeout=2.0)
        self._poller = None
        self._session = None

    def _stop_session(self) -> None:
        with self._lock:
            self._stop_session_locked()

    def _poller_loop(self) -> None:
        """Background thread: poll /music_state, advance on track end."""
        while not self._poller_stop.is_set():
            self._poller_stop.wait(_POLL_INTERVAL)
            if self._poller_stop.is_set():
                break
            try:
                self._poll_once()
            except Exception:  # noqa: BLE001 - poller must never crash the session
                pass

    def _poll_once(self) -> None:
        with self._lock:
            session = self._session
            browser = self.browser
        if session is None or browser is None:
            return
        try:
            state = browser.music_state()
        except Exception:  # noqa: BLE001
            return
        if not state.get("ok"):
            return
        data = state.get("data") or {}
        if not data.get("playing") and data.get("ended"):
            # Track ended: advance to next track, leave a pending review.
            self._advance_session(data.get("title", ""), data.get("url", ""))

    def _advance_session(self, finished_title: str, finished_url: str) -> None:
        """Track ended: record history, leave pending review, start next track."""
        with self._lock:
            profile = self._load()
            session = self._session
            if session is None:
                return
            history = profile.get("history", [])
            if finished_title:
                history.append({
                    "title": finished_title[:300],
                    "url": finished_url,
                    "played_at": _now(),
                    "reviewed": False,
                })
                profile["history"] = history[-500:]
            # Pending review lives on the profile (not the session) so it
            # survives track advances until the user answers or a new track
            # starts. Silence = keep going in the same order.
            profile["pending_review"] = {
                "title": finished_title,
                "url": finished_url,
                "asked_at": _now(),
            }
            session["track_started_at"] = None
            session["current_track"] = None
            self._save(profile)

        # Start the next track outside the lock (play may block).
        self._play_next_track(profile)

    def _play_next_track(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Pop the next queue entry and play it; return the tool result dict."""
        with self._lock:
            session = self._session
            if session is None:
                return {"active": False, "message": "No music session active."}
            if self._queue_index >= len(self._queue):
                session["active"] = False
                session["current_track"] = None
                self._save(profile)
                return {
                    "active": False,
                    "message": "The music queue is done. Ask me to play music for a new session.",
                }
            entry = self._queue[self._queue_index]
            self._queue_index += 1
            session["current_track"] = entry
            session["track_started_at"] = _now()
            session["plays"] = session.get("plays", 0) + 1
            # A new track starts: the previous track's review window closes
            # (silence already meant "keep going").
            profile["pending_review"] = None
            profile["last_queue_index"] = self._queue_index
            self._save(profile)

        if self.browser is None:
            with self._lock:
                session["active"] = False
                session["current_track"] = None
                self._save(profile)
            raise RuntimeError(
                "automatic music playback needs Alan's browser sidecar. "
                "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
            )

        query = entry["query"]
        dislikes = list(
            dict.fromkeys(
                d for d in profile.get("dislikes", []) if d.strip()
            )
        )[:4]
        try:
            playback = self.browser.play_music(query, dislikes=dislikes)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                session["current_track"] = None
                self._save(profile)
            return {"active": False, "error": f"playback failed: {exc}"}

        if not playback.ok or not playback.data.get("playing"):
            with self._lock:
                self._stop_session_locked()
                self._save(profile)
            return {"active": False, "error": playback.error or "YouTube Music did not confirm playback"}

        title = str(playback.title or entry["title"])
        url = str(playback.url or "")
        with self._lock:
            session["current_track"] = {
                "title": title,
                "url": url,
                "query": query,
                "started_at": _now(),
            }
            session["pending_review"] = None  # new track, no review yet
            history = profile.get("history", [])
            history.append({
                "title": title[:300],
                "url": url,
                "query": query[:240],
                "played_at": _now(),
                "reviewed": False,
            })
            profile["history"] = history[-500:]
            profile["awaiting_feedback"] = True
            self._save(profile)

        return {
            "active": True,
            "playing": True,
            "track": title,
            "url": url,
            "query": query,
            "service": "youtube_music",
            "follow_up": (
                "When this one ends I'll play the next in the queue. Tell me "
                "what you thought of it -- or say nothing and I'll keep going."
            ),
        }

    def _format_play_result(self, result: dict[str, Any]) -> str:
        """Convert a play result dict into a natural-language spoken response."""
        if not result.get("active"):
            msg = result.get("error", "Couldn't start playback.")
            if result.get("migrated"):
                msg += " (your music profile was migrated to the new format.)"
            return msg

        track = result.get("track") or result.get("current_track", {}).get("title", "a track")
        service = result.get("service", "YouTube Music")
        service_name = {"youtube_music": "YouTube Music", "spotify": "Spotify"}.get(
            service, service
        )
        return f"Now playing {track} on {service_name}."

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
        if not item or not 1 <= int(rating) <= 5:
            raise ValueError("rating needs an item and a number from 1 to 5")
        profile = self._load()
        rating = int(rating)

        # A pending review (track that just ended) takes precedence for
        # "this song / that song / last".
        pending = profile.get("pending_review") or {}
        if item.lower() in ("last", "this song", "that song", "this track", "that track"):
            if pending.get("title"):
                item = str(pending["title"])
            else:
                item = str(profile.get("last_query", "")).strip() or item

        profile["ratings"][item] = rating
        profile["awaiting_feedback"] = False
        profile["pending_review"] = None  # review window closed either way

        if rating <= 2:
            # Soft-avoid: disliked for now, not forever. Re-enter the pool
            # after _SOFT_AVOID_DAYS; only repeated rejections on separate
            # days promote to permanent dislikes.
            soft = profile.setdefault("soft_avoid", {})
            now = _now()
            entry = soft.get(item, {})
            entry["count"] = int(entry.get("count", 0)) + 1
            entry["last_rejected"] = now
            if entry["count"] >= 3 and _days_since(entry.get("first_rejected")) >= _SOFT_AVOID_DAYS:
                # Promote to permanent dislikes after 3 rejections across days.
                if item not in profile["dislikes"]:
                    profile["dislikes"].append(item)
            else:
                entry.setdefault("first_rejected", now)
            soft[item] = entry
            profile["dislikes"] = [d for d in profile["dislikes"] if d != item]
        elif rating >= 4:
            # Liked: remove from soft-avoid and dislikes.
            soft = profile.setdefault("soft_avoid", {})
            soft.pop(item, None)
            profile["dislikes"] = [d for d in profile["dislikes"] if d != item]

        self._save(profile)
        return f"Saved {rating}/5 for {item} in your local music profile."

    def _status(self) -> ToolSpec:
        return ToolSpec(name="music.status", description="Show the local music taste profile and discovery schedule.", input_schema={"type": "object", "properties": {}, "required": []}, output_schema={"type": "string"}, risk=RiskLevel.SAFE, permissions=("music.profile.read",), timeout=15.0, executor=self._do_status, tags=("music", "local"))

    def _do_status(self) -> str:
        p = self._load()
        state = self.session_state()
        parts = [
            f"Music profile: service={p['preferred_service']}",
            f"artists={', '.join(p['artists']) or 'none'}",
            f"genres={', '.join(p['genres']) or 'none'}",
            f"moods={', '.join(p['moods']) or 'none'}",
            f"dislikes={', '.join(p['dislikes']) or 'none'}",
            f"ratings={len(p['ratings'])}",
            f"played tracks={len(p['history'])}",
            f"Taste test {'complete' if p['taste_test_step'] >= len(_QUESTIONS) else 'in progress'}",
        ]
        if state.get("active"):
            ct = state.get("current_track") or {}
            parts.append(
                f"Session: active, playing {ct.get('title', 'a track')} "
                f"({state.get('queue_remaining', 0)} more queued)"
            )
        pr = p.get("pending_review") or {}
        if pr.get("title"):
            parts.append(
                f"Pending review: \"{pr['title']}\" (rate it with /rate this song 1-5, "
                f"or say nothing to keep playing)"
            )
        soft = p.get("soft_avoid", {})
        active_avoid = [
            item for item, meta in soft.items()
            if isinstance(meta, dict) and _days_since(meta.get("last_rejected")) < _SOFT_AVOID_DAYS
        ]
        if active_avoid:
            parts.append(f"Soft-avoided this session: {', '.join(active_avoid[:5])}")
        return ". ".join(parts) + "."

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
        """Start or advance a music session.

        First call with a generic query ("play music") begins a session and
        plays track 1. While a session is active the background poller watches
        /music_state and advances automatically when a track ends. Passing a
        specific query starts a fresh session for that query.

        An explicit ``service="spotify"`` is a one-shot fallback: it opens a
        Spotify search URL and does not start a session.
        """
        profile = self._load()
        profile, migrated = self._migrate_profile(profile)
        query = query.strip()
        chosen = service.strip().lower() or profile["preferred_service"]
        if chosen not in ("youtube_music", "spotify"):
            chosen = profile["preferred_service"]

        # Explicit Spotify: one-shot search URL, no session.
        if chosen == "spotify":
            url = _search_url("spotify", query)
            result = opening.launch(url)
            if result.get("launched"):
                p = profile
                p["last_query"] = query
                self._save(p)
            return {
                "service": "spotify",
                "query": query,
                "playing": bool(result.get("launched")),
                "url": url,
                "track": "",
                "follow_up": "",
            }

        # YouTube Music: session loop.
        # A specific (non-generic) query always starts a fresh session.
        if query and not _is_personalized_request(query):
            self._stop_session()
            if self.browser is None:
                raise RuntimeError(
                    "automatic music playback needs Alan's browser sidecar. "
                    "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
                )
            result = self._start_session(query, profile)
            result["migrated"] = migrated
            return self._format_play_result(result)

        # Generic request: resume an active session, or start a new one.
        with self._lock:
            if self._session is not None:
                # If the session has no current track (playback failed earlier),
                # treat it as stale and start fresh.
                if self._session.get("current_track") is not None:
                    state = self._session_state()
                    return (
                        f"A music session is already playing. "
                        f"Current: {state.get('current_track', {}).get('title', 'a track')}."
                    )
                # Stale session: clear it and fall through to start fresh.
                self._stop_session_locked()
                self._save(profile)

        if int(profile.get("taste_test_step", 0)) < len(_QUESTIONS):
            return self._do_taste()

        # Playback needs the browser sidecar; fail fast here so the error is
        # clear even when the queue is empty.
        if self.browser is None:
            raise RuntimeError(
                "automatic music playback needs Alan's browser sidecar. "
                "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
            )

        return self._format_play_result(self._start_session("", profile))

    def _next_track(self) -> str:
        """Skip to the next track in the current music session."""
        with self._lock:
            session = self._session
            if session is None or not self._queue:
                return "No music session active."
            self._queue_index += 1
            if self._queue_index >= len(self._queue):
                self._queue_index = len(self._queue) - 1
                session["active"] = False
                session["current_track"] = None
                self._save(self._load())
                return "Reached the end of the queue. Ask me to play music for a new session."
            entry = self._queue[self._queue_index]
            session["current_track"] = entry
            session["track_started_at"] = _now()
            session["plays"] = session.get("plays", 0) + 1
            profile["pending_review"] = None
            profile = self._load()
            profile["last_queue_index"] = self._queue_index
            self._save(profile)

        # Send media "next track" key to the browser so YouTube Music skips
        # to the next track. Fall back to play_music if that doesn't work.
        if self.browser is None:
            raise RuntimeError(
                "automatic music playback needs Alan's browser sidecar. "
                "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
            )
        try:
            if _media_command("next"):
                entry = self._queue[self._queue_index]
                title = str(entry.get("title", entry.get("query", "a track")))
                url = str(entry.get("url", ""))
                query = str(entry.get("query", ""))
                with self._lock:
                    session["current_track"] = {
                        "title": title,
                        "url": url,
                        "query": query,
                        "started_at": _now(),
                    }
                    session["pending_review"] = None
                    profile = self._load()
                    history = profile.get("history", [])
                    history.append({
                        "title": title[:300],
                        "url": url,
                        "query": query[:240],
                        "played_at": _now(),
                        "reviewed": False,
                    })
                    profile["history"] = history[-500:]
                    profile["awaiting_feedback"] = True
                    self._save(profile)
                return self._format_play_result({
                    "active": True, "playing": True, "track": title, "url": url,
                    "query": query, "service": "youtube_music",
                    "follow_up": (
                        "Playing the next track. "
                        "Tell me what you thought, or say nothing and I'll keep going."
                    ),
                })
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                session["current_track"] = None
                self._save(profile)
            return f"playback failed: {exc}"

        # Fallback: play the next queue item via the sidecar
        entry = self._queue[self._queue_index]
        query = entry["query"]
        dislikes = list(
            dict.fromkeys(
                d for d in profile.get("dislikes", []) if d.strip()
            )
        )[:4]
        try:
            playback = self.browser.play_music(query, dislikes=dislikes)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                session["current_track"] = None
                self._save(profile)
            return f"playback failed: {exc}"

        if not playback.ok or not playback.data.get("playing"):
            with self._lock:
                session["current_track"] = None
                self._save(profile)
            return playback.error or "YouTube Music did not confirm playback"

        title = str(playback.title or entry["title"])
        url = str(playback.url or "")
        with self._lock:
            session["current_track"] = {
                "title": title,
                "url": url,
                "query": query,
                "started_at": _now(),
            }
            session["pending_review"] = None
            history = profile.get("history", [])
            history.append({
                "title": title[:300],
                "url": url,
                "query": query[:240],
                "played_at": _now(),
                "reviewed": False,
            })
            profile["history"] = history[-500:]
            profile["awaiting_feedback"] = True
            self._save(profile)

        return self._format_play_result({
            "active": True, "playing": True, "track": title, "url": url,
            "query": query, "service": "youtube_music",
            "follow_up": (
                "When this one ends I'll play the next in the queue. "
                "Tell me what you thought, or say nothing and I'll keep going."
            ),
        })

    def _previous_track(self) -> str:
        """Go back to the previous track in the current music session."""
        with self._lock:
            session = self._session
            if session is None or not self._queue:
                return "No music session active."
            self._queue_index -= 1
            if self._queue_index < 0:
                self._queue_index = 0
                return (
                    "You're at the first track in the queue. "
                    f"Current: {session.get('current_track', {}).get('title', 'a track')}."
                )
            entry = self._queue[self._queue_index]
            session["current_track"] = entry
            session["track_started_at"] = _now()
            session["plays"] = session.get("plays", 0) + 1
            profile = self._load()
            profile["last_queue_index"] = self._queue_index
            self._save(profile)

        if self.browser is None:
            raise RuntimeError(
                "automatic music playback needs Alan's browser sidecar. "
                "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
            )
        query = entry["query"]
        dislikes = list(
            dict.fromkeys(
                d for d in profile.get("dislikes", []) if d.strip()
            )
        )[:4]
        try:
            playback = self.browser.play_music(query, dislikes=dislikes)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                session["current_track"] = None
                self._save(profile)
            return f"playback failed: {exc}"

        if not playback.ok or not playback.data.get("playing"):
            with self._lock:
                session["current_track"] = None
                self._save(profile)
            return playback.error or "YouTube Music did not confirm playback"

        title = str(playback.title or entry["title"])
        url = str(playback.url or "")
        with self._lock:
            session["current_track"] = {
                "title": title,
                "url": url,
                "query": query,
                "started_at": _now(),
            }
            session["pending_review"] = None
            profile = self._load()
            history = profile.get("history", [])
            history.append({
                "title": title[:300],
                "url": url,
                "query": query[:240],
                "played_at": _now(),
                "reviewed": False,
            })
            profile["history"] = history[-500:]
            profile["awaiting_feedback"] = True
            self._save(profile)

        return self._format_play_result({
            "active": True, "playing": True, "track": title, "url": url,
            "query": query, "service": "youtube_music",
            "follow_up": (
                "Playing the previous track. "
                "Tell me what you thought, or say nothing and I'll keep going."
            ),
        })

    def _skip(self) -> str:
        """Skip to the next track (alias for next_track)."""
        return self._next_track()

    def _pause(self) -> str:
        """Pause or resume the current music track."""
        if self.browser is None:
            raise RuntimeError(
                "automatic music playback needs Alan's browser sidecar. "
                "Start it with scripts\\browser-serve.ps1 -MusicPlayback."
            )
        result = self.browser.play_music("", dislikes=[])
        # The sidecar interprets an empty query as play-pause toggle
        if result.ok:
            playing = result.data.get("playing", False)
            return (
                "Resumed playback." if playing else "Paused playback."
            )
        return result.error or "could not pause/resume"

    def _stop(self) -> str:
        """Stop the current music session entirely."""
        with self._lock:
            session = self._session
            if session is None:
                return "No music session active."
            self._stop_session_locked()
            self._save(self._load())

        if self.browser is None:
            return "Music session stopped."

        # Send media stop key to the browser
        try:
            _send_keys([0xB2])  # VK_MEDIA_STOP
        except Exception:  # noqa: BLE001
            pass

        return "Music stopped."

    def _queue(self) -> str:
        """Show the current music queue with track positions."""
        with self._lock:
            session = self._session
            queue = list(self._queue)
            index = self._queue_index
        if session is None or not queue:
            return "No music queue active. Ask me to play music to start a session."

        lines = ["Current music queue:"]
        for i, entry in enumerate(queue):
            marker = " ▶" if i == index else "  "
            title = entry.get("title", entry.get("query", "unknown track"))
            lines.append(f"  {marker} {i + 1}. {title}")
        current = session.get("current_track", {})
        if current:
            lines.append(f"\nNow playing: {current.get('title', 'a track')}")
        lines.append(f"\n{len(queue)} track(s) total, {len(queue) - index - 1} remaining after current.")
        return "\n".join(lines)

    def _next_track_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.next_track",
            description="Skip to the next track in the current music session.",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "object"},
            risk=RiskLevel.SAFE,
            permissions=("music.play",),
            timeout=60.0,
            executor=self._next_track,
            tags=("music", "playback", "next"),
        )

    def _previous_track_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.previous_track",
            description="Go back to the previous track in the current music session.",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "object"},
            risk=RiskLevel.SAFE,
            permissions=("music.play",),
            timeout=60.0,
            executor=self._previous_track,
            tags=("music", "playback", "previous"),
        )

    def _skip_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.skip",
            description="Skip to the next track (alias for next_track).",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "object"},
            risk=RiskLevel.SAFE,
            permissions=("music.play",),
            timeout=60.0,
            executor=self._skip,
            tags=("music", "playback", "skip"),
        )

    def _pause_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.pause",
            description="Pause or resume the current music track.",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "object"},
            risk=RiskLevel.SAFE,
            permissions=("music.play",),
            timeout=60.0,
            executor=self._pause,
            tags=("music", "playback", "pause"),
        )

    def _stop_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.stop",
            description="Stop the current music session entirely.",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "object"},
            risk=RiskLevel.SAFE,
            permissions=("music.play",),
            timeout=60.0,
            executor=self._stop,
            tags=("music", "playback", "stop"),
        )

    def _queue_tool(self) -> ToolSpec:
        return ToolSpec(
            name="music.queue",
            description="Show the current music queue with track positions.",
            input_schema={"type": "object", "properties": {}, "required": []},
            output_schema={"type": "object"},
            risk=RiskLevel.SAFE,
            permissions=("music.profile.read",),
            timeout=15.0,
            executor=self._queue,
            tags=("music", "queue", "list"),
        )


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


def _days_since(iso: str | None) -> float:
    """Days since an ISO timestamp; infinite when never recorded."""
    if not iso:
        return float("inf")
    try:
        then = datetime.fromisoformat(str(iso))
    except ValueError:
        return float("inf")
    return (datetime.now(timezone.utc) - then).total_seconds() / 86400.0
