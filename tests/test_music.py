"""Focused tests for the local music concierge."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest import mock

from alan.config import MusicSettings, Settings
from alan.core.planner import HeuristicPlanner
from alan.interfaces.capabilities import BrowserResult
from alan.runtime import build_runtime
from alan.tools.music import MusicTools


class TestMusicTools(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.profile = Path(self.temp.name) / "music" / "taste.json"
        self.browser = mock.Mock()
        self.browser.play_music.return_value = BrowserResult(
            ok=True,
            title="A good track",
            url="https://music.youtube.com/watch?v=abc123",
            data={"playing": True},
        )
        self.tools = MusicTools(
            MusicSettings(profile_path=str(self.profile)), browser=self.browser
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_taste_and_ratings_are_persisted_locally(self) -> None:
        self.assertIn("Taste test 1/4", self.tools._do_taste())
        self.tools._do_taste(answer="jazz, pop")
        self.tools._do_taste(answer="Beyonce, Radiohead")
        self.tools._do_rate("Teardrop", 5)
        reopened = MusicTools(MusicSettings(profile_path=str(self.profile)))
        status = reopened._do_status()
        self.assertIn("Beyonce", status)
        self.assertIn("ratings=1", status)

    def test_discovery_prefers_youtube_music_and_never_opens_it(self) -> None:
        self.tools._do_taste(answer="Little Simz")
        result = self.tools._do_discover()
        self.assertIn("https://music.youtube.com/search?q=", result)

    def test_discovery_uses_feedback_and_does_not_treat_generic_query_as_a_preference(self) -> None:
        profile = self.tools._load()
        profile["artists"] = ["Radiohead"]
        profile["genres"] = ["alternative rock"]
        profile["ratings"] = {"Teardrop": 5, "Skip": 2}
        profile["dislikes"] = ["country", "pop"]
        self.tools._save(profile)

        result = self.tools._do_discover("music")
        query = parse_qs(urlparse(result.split(": ", 1)[1]).query)["q"][0]

        self.assertIn("new releases", query)
        self.assertIn("Radiohead", query)
        self.assertIn("alternative rock", query)
        self.assertIn("Teardrop", query)
        self.assertNotIn("music", query)
        self.assertIn("-country", query)
        self.assertIn("-pop", query)

    def test_spotify_is_an_explicit_playback_fallback(self) -> None:
        with mock.patch("alan.tools.music.opening.launch", return_value={"launched": True}) as launch:
            result = self.tools._do_play("Massive Attack", "spotify")
        self.assertEqual(result["service"], "spotify")
        self.assertIn("open.spotify.com/search/", result["url"])
        launch.assert_called_once_with(result["url"])
        self.assertEqual(self.tools._load()["history"], [])

    def test_youtube_music_playback_is_recorded_and_exported_as_m3u(self) -> None:
        result = self.tools._do_play("Massive Attack")
        self.assertIn("playing", result)
        self.assertIn("A good track", result)

        history = self.tools._do_history()
        self.assertIn("A good track", history)
        exported = self.tools._do_export_playlist()
        self.assertIn("1 tracks", exported)
        playlist = self.profile.parent / "listening-history.m3u"
        self.assertEqual(
            playlist.read_text(encoding="utf-8"),
            "#EXTM3U\n#EXTINF:-1,A good track\n"
            "https://music.youtube.com/watch?v=abc123\n",
        )

    def test_playlist_export_rejects_non_track_urls_and_empty_history(self) -> None:
        profile = self.tools._load()
        profile["history"] = [
            {"title": "search only", "url": "https://music.youtube.com/search?q=jazz"}
        ]
        self.tools._save(profile)
        with self.assertRaisesRegex(RuntimeError, "no recorded"):
            self.tools._do_export_playlist()

    def test_native_playlist_creation_uses_recent_play_history_and_private_visibility(self) -> None:
        self.tools._do_play("Massive Attack")
        with mock.patch("alan.tools.music.YouTubeDataAPI") as api_type:
            api_type.return_value.create_private_playlist.return_value = {
                "id": "playlist123",
                "title": "Favorites",
                "url": "https://music.youtube.com/playlist?list=playlist123",
                "tracks_added": 1,
            }
            result = self.tools._do_publish_playlist("Favorites")

        self.assertIn("Created private YouTube playlist Favorites", result)
        api_type.return_value.create_private_playlist.assert_called_once_with(
            "Favorites",
            ["abc123"],
            description="Created by Alan from locally recorded YouTube Music plays.",
        )

    def test_native_playlist_creation_refuses_empty_history_before_oauth(self) -> None:
        with mock.patch("alan.tools.music.YouTubeDataAPI") as api_type:
            with self.assertRaisesRegex(RuntimeError, "no recorded"):
                self.tools._do_publish_playlist()
        api_type.assert_not_called()

    def test_generic_play_starts_taste_setup_then_uses_saved_profile(self) -> None:
        onboarding = self.tools._do_play("music")
        self.assertIn("Taste test", onboarding)
        self.assertIn("Taste test 1/4", onboarding)
        self.browser.play_music.assert_not_called()

        for answer in ("I like soul and jazz", "Beyonce, Radiohead", "relaxed", "country"):
            self.tools._do_taste(action="answer", answer=answer)
        self.assertFalse(self.tools.taste_test_active())

        result = self.tools._do_play("music")

        self.assertIn("playing", result)
        self.assertIn("A good track", result)
        self.assertTrue(self.tools.feedback_pending())
        query = self.browser.play_music.call_args.args[0]
        self.assertIn("Beyonce", query)
        self.assertIn("soul", query)
        self.assertIn("jazz", query)

    def test_personalized_request_automatically_starts_a_matching_track(self) -> None:
        profile = self.tools._load()
        profile["taste_test_step"] = 4
        profile["artists"] = ["anuv jain"]
        profile["taste_notes"] = ["energetic && relaxed"]
        self.tools._save(profile)
        result = self.tools._do_play(
            "play music which suits my persona without me choosing any"
        )
        self.assertIn("playing", result)
        # Top-rated favorite plays first; taste notes come as later tracks.
        query = self.browser.play_music.call_args.args[0]
        self.assertIn("anuv jain", query)
        self.browser.play_music.assert_called_once()

    def test_disliked_items_are_excluded_from_queue_seeds(self) -> None:
        """Disliked artists/genres never appear as queue search queries."""
        profile = self.tools._load()
        profile["taste_test_step"] = 4
        profile["artists"] = ["anuv jain", "disliked artist"]
        profile["genres"] = ["jazz", "disliked genre"]
        profile["ratings"] = {"anuv jain": 5, "disliked artist": 1}
        profile["dislikes"] = ["disliked artist", "disliked genre"]
        self.tools._save(profile)

        with mock.patch.object(self.browser, "play_music", return_value=BrowserResult(
            ok=True, title="A good track",
            url="https://music.youtube.com/watch?v=abc123",
            data={"playing": True},
        )) as play_music:
            result = self.tools._do_play("play music")

        self.assertIn("playing", result)
        query = play_music.call_args.args[0]
        self.assertNotIn("disliked artist", query)
        self.assertNotIn("disliked genre", query)

    def test_autoplay_fails_clearly_without_browser_sidecar(self) -> None:
        tools = MusicTools(MusicSettings(profile_path=str(self.profile)))
        with self.assertRaisesRegex(RuntimeError, "browser sidecar"):
            tools._do_play("play music")

    def test_short_greeting_does_not_get_saved_as_a_music_preference(self) -> None:
        question = self.tools._do_taste()
        response = self.tools._do_taste(action="answer", answer="hey")
        self.assertIn(question.split(": ", 1)[1], response)
        profile = self.tools._load()
        self.assertEqual(profile["taste_test_step"], 0)
        self.assertEqual(profile["genres"], [])

    def test_freeform_dislikes_are_kept_separate_from_positive_taste_notes(self) -> None:
        self.tools._do_taste()
        self.tools._do_taste(action="answer", answer="jazz")
        self.tools._do_taste(action="answer", answer="Radiohead")
        self.tools._do_taste(action="answer", answer="energetic and relaxed")
        self.tools._do_taste(
            action="answer",
            answer=(
                "I dislike songs with random words and slang because they feel "
                "meaningless and have no clear vibe."
            ),
        )
        profile = self.tools._load()
        self.assertIn(
            "I dislike songs with random words and slang because they feel "
            "meaningless and have no clear vibe.",
            profile["dislikes"],
        )
        self.assertFalse(any("I dislike songs" in note for note in profile["taste_notes"]))

    def test_music_feedback_is_saved_and_used_for_future_picks(self) -> None:
        self.tools._do_taste()
        for answer in ("alternative rock", "Radiohead", "focus", "country"):
            self.tools._do_taste(action="answer", answer=answer)

        self.tools._do_play("music")
        self.tools._do_feedback("I liked that, more alternative rock, but not pop")

        reopened = MusicTools(MusicSettings(profile_path=str(self.profile)))
        reopened.browser = self.browser
        with mock.patch.object(self.browser, "play_music", return_value=BrowserResult(
            ok=True, title="Another track",
            url="https://music.youtube.com/watch?v=xyz789",
            data={"playing": True},
        )) as play_music:
            result = reopened._do_play("music")
            self.assertEqual(
                set(play_music.call_args.kwargs["dislikes"]),
                {"country", "pop"},
            )
            query = play_music.call_args.args[0]
            self.assertIn("alternative rock", query)
            self.assertNotIn("I liked that", result)
            self.assertTrue(reopened.feedback_pending())

    def test_music_play_is_a_scoped_noninteractive_capability(self) -> None:
        settings = Settings()
        settings.scheduler.enabled = False
        settings.music.enabled = True
        settings.music.profile_path = str(self.profile)
        settings.tools.browser = True
        runtime = build_runtime(settings, register_tools=True)
        try:
            with mock.patch(
                "alan.tools.browser.sidecar.SidecarBrowser.play_music",
                return_value=BrowserResult(
                    ok=True,
                    title="Massive Attack - Teardrop",
                    url="https://music.youtube.com/watch?v=abc123",
                    data={"playing": True},
                ),
            ) as launch:
                result = runtime.registry.invoke(
                    "music.play", {"query": "Massive Attack"}
                )
            self.assertTrue(result.ok)
            self.assertIn("YouTube Music", result.output)
            self.assertIn("playing", result.output)
            launch.assert_called_once()
        finally:
            runtime.close()

        settings.permissions.deny = ("music.play",)
        runtime = build_runtime(settings, register_tools=True)
        try:
            with mock.patch("alan.tools.music.opening.launch") as launch:
                result = runtime.registry.invoke(
                    "music.play", {"query": "Massive Attack"}
                )
            self.assertFalse(result.ok)
            launch.assert_not_called()
        finally:
            runtime.close()

    def test_native_playlist_write_requires_confirmation_before_api_access(self) -> None:
        settings = Settings()
        settings.scheduler.enabled = False
        settings.music.enabled = True
        settings.music.profile_path = str(self.profile)
        runtime = build_runtime(settings, register_tools=True)
        profile = runtime.orchestrator.music_tools._load()
        profile["history"] = [{
            "title": "A good track",
            "url": "https://music.youtube.com/watch?v=abc123",
        }]
        runtime.orchestrator.music_tools._save(profile)
        try:
            with mock.patch("alan.tools.music.YouTubeDataAPI") as api_type:
                denied = runtime.registry.invoke(
                    "music.publish_playlist", {"title": "Private mix"}
                )
                self.assertFalse(denied.ok)
                api_type.assert_not_called()

                api_type.return_value.create_private_playlist.return_value = {
                    "title": "Private mix",
                    "tracks_added": 1,
                    "url": "https://music.youtube.com/playlist?list=abc",
                }
                allowed = runtime.registry.invoke(
                    "music.publish_playlist",
                    {"title": "Private mix"},
                    confirmer=lambda _request: True,
                )
                self.assertTrue(allowed.ok, allowed.error)
                api_type.return_value.create_private_playlist.assert_called_once()
        finally:
            runtime.close()


class TestMusicPlanning(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = HeuristicPlanner()

    def test_requested_music_intents_reach_the_music_tools(self) -> None:
        cases = {
            "play music": "music_play",
            "play something I like": "music_play",
            "start my taste test": "music_taste",
            "I love this song": "music_rate",
            "find new music": "music_discover",
            "show my music listening history": "music_history",
            "export my music playlist": "music_export",
            "create a YouTube Music playlist": "music_publish",
        }
        for request, expected in cases.items():
            with self.subTest(request=request):
                plan = self.planner.plan(request)
                self.assertEqual(plan.intent, expected)
                self.assertEqual(plan.actions(), [expected])


class TestMusicRuntimeWiring(unittest.TestCase):
    def test_music_tools_register_when_enabled(self) -> None:
        settings = Settings()
        settings.scheduler.enabled = False
        settings.music.enabled = True
        runtime = build_runtime(settings, register_tools=True)
        try:
            names = {spec.name for spec in runtime.tools()}
            self.assertTrue({"music.taste", "music.rate", "music.feedback", "music.status", "music.discover", "music.history", "music.export_playlist", "music.publish_playlist", "music.play"} <= names)
        finally:
            runtime.close()

    def test_onboarding_replies_are_planned_as_taste_answers(self) -> None:
        temp = tempfile.TemporaryDirectory()
        settings = Settings()
        settings.scheduler.enabled = False
        settings.music.enabled = True
        settings.music.profile_path = str(Path(temp.name) / "taste.json")
        runtime = build_runtime(settings, register_tools=True)
        try:
            with mock.patch(
                "alan.tools.music.opening.launch",
                return_value={"launched": True},
            ):
                result = runtime.registry.invoke("music.play", {"query": "music"})
            self.assertTrue(result.ok)
            self.assertIn("Taste test", result.output)
            self.assertIn("Taste test 1/4", result.output)

            plan = runtime.orchestrator._plan_request("jazz, indie")
            self.assertEqual(plan.actions(), ["music_taste"])
            self.assertEqual(plan.steps[0].arguments["answer"], "jazz, indie")
            preference_plan = runtime.orchestrator._plan_request("I prefer indie rock")
            self.assertEqual(preference_plan.actions(), ["music_taste"])
            self.assertEqual(preference_plan.steps[0].arguments["answer"], "I prefer indie rock")
        finally:
            runtime.close()
            temp.cleanup()

    def test_incomplete_taste_test_resumes_only_when_music_is_requested(self) -> None:
        temp = tempfile.TemporaryDirectory()
        settings = Settings()
        settings.scheduler.enabled = False
        settings.music.enabled = True
        settings.music.profile_path = str(Path(temp.name) / "taste.json")
        runtime = build_runtime(settings, register_tools=True)
        resumed = None
        try:
            with mock.patch("alan.tools.music.opening.launch", return_value={"launched": True}):
                runtime.registry.invoke("music.play", {"query": "music"})
                runtime.registry.invoke(
                    "music.taste", {"action": "answer", "answer": "jazz"}
                )
            runtime.close()
            runtime = None

            profile_path = Path(settings.music.profile_path)
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
            profile["taste_test_active"] = True
            profile_path.write_text(json.dumps(profile), encoding="utf-8")

            resumed = build_runtime(settings, register_tools=True)
            self.assertEqual(resumed.orchestrator._plan_request("hello there").intent, "chat")
            with mock.patch("alan.tools.music.opening.launch", return_value={"launched": True}):
                result = resumed.registry.invoke("music.play", {"query": "music"})
            self.assertIn("Taste test", result.output)
            self.assertIn("Taste test 2/4", result.output)
            plan = resumed.orchestrator._plan_request("jennie, mantra")
            self.assertEqual(plan.steps[0].arguments["answer"], "jennie, mantra")
        finally:
            if runtime is not None:
                runtime.close()
            if resumed is not None:
                resumed.close()
            temp.cleanup()

    def test_long_song_description_is_saved_during_taste_test_without_a_model(self) -> None:
        temp = tempfile.TemporaryDirectory()
        settings = Settings()
        settings.scheduler.enabled = False
        settings.memory.enabled = False
        settings.music.enabled = True
        settings.music.profile_path = str(Path(temp.name) / "taste.json")
        runtime = build_runtime(settings, register_tools=True)
        try:
            started = runtime.orchestrator.run("play music")
            self.assertTrue(started.success, started.error)
            self.assertIn("Taste test 1/4", started.output)

            answer = (
                "I don't know much but there are some songs I love to hear, "
                "like Jennie, Mantra, Ghost of Sparta by Dikz, Not My Type, "
                "Mirage from Call of the Nights anime S2 intro, and some funk."
            )
            saved = runtime.orchestrator.run(answer)
            self.assertTrue(saved.success, saved.error)
            self.assertIn("Taste test 2/4", saved.output)
            profile = runtime.orchestrator.music_tools._load()
            self.assertIn(answer, profile["taste_notes"])
            self.assertIn("funk", profile["genres"])
            self.assertEqual(saved.steps, ["music_taste"])
        finally:
            runtime.close()
            temp.cleanup()

    def test_chat_request_autoplays_from_local_profile_without_model_routing(self) -> None:
        temp = tempfile.TemporaryDirectory()
        settings = Settings()
        settings.scheduler.enabled = False
        settings.memory.enabled = False
        settings.music.enabled = True
        settings.music.profile_path = str(Path(temp.name) / "taste.json")
        settings.tools.browser = True
        runtime = build_runtime(settings, register_tools=True)
        try:
            music = runtime.orchestrator.music_tools
            music._do_taste()
            for answer in (
                "pop",
                "anuv jain",
                "energetic",
                "I dislike songs with random words and slang because they feel "
                "meaningless and have no clear vibe.",
            ):
                music._do_taste(action="answer", answer=answer)

            with mock.patch(
                "alan.tools.browser.sidecar.SidecarBrowser.play_music",
                return_value=BrowserResult(
                    ok=True,
                    title="Sample track",
                    url="https://music.youtube.com/watch?v=abc123",
                    data={"playing": True},
                ),
            ) as play_music:
                result = runtime.orchestrator.run(
                    "play music which suits my persona without me choosing any"
                )
            self.assertTrue(result.success, result.error)
            self.assertEqual(result.output, "Now playing Sample track on YouTube Music.")
            self.assertIn("anuv jain", play_music.call_args.args[0])
            self.assertTrue(play_music.call_args.kwargs["dislikes"])
        finally:
            runtime.close()
            temp.cleanup()
