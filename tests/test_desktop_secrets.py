from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen
from unittest import mock
from http.server import ThreadingHTTPServer

from alan.desktop.credentials import looks_like_api_key, save_provider_api_keys
from alan.config import (
    CUSTOM_PROVIDERS_FILE,
    _custom_provider_env,
    load_custom_providers,
    save_custom_providers,
)
from alan.desktop.neon_server import (
    NeonHandler,
    _chat_response,
    _public_custom_provider,
)
from alan.provider_setup import (
    ALIASES,
    Candidate,
    HOSTS,
    PRESETS,
    _find_key,
    _finish,
    _paid_vendor,
    _parse,
    _probe_completion,
    maybe_handle,
)


class AlanStub:
    def __init__(self):
        self.messages = []

    def ask(self, message):
        self.messages.append(message)
        return "reply"


class DesktopSecretHandlingTest(unittest.TestCase):
    def test_recognized_key_shapes_are_detected(self):
        self.assertTrue(looks_like_api_key("Use this key sk-12345678901234567890"))
        self.assertTrue(looks_like_api_key("api_key=abcdefghijklmno"))
        self.assertTrue(looks_like_api_key("My API key is abcdefghijklmnop"))
        self.assertTrue(
            looks_like_api_key(
                "xai-test-fake-key-not-a-real-secret-0000000000"
            ),
            "an xAI key must be treated as sensitive",
        )
        self.assertTrue(looks_like_api_key("nvapi-" + "a" * 44))
        self.assertFalse(looks_like_api_key("Please configure OpenAI for me"))

    def test_key_message_is_never_forwarded_to_alan(self):
        alan = AlanStub()

        with mock.patch(
            "alan.desktop.credentials.save_provider_api_keys"
        ) as save_keys:
            response = _chat_response(
                "Groq API key: gsk_012345678901234567890123", alan
            )

        self.assertTrue(response["sensitive"])
        self.assertTrue(response["configured"])
        self.assertNotIn("api_key", response)
        save_keys.assert_called_once_with(
            {"groq": "gsk_012345678901234567890123"}
        )
        self.assertEqual(alan.messages, [])

    def test_paid_key_is_refused_and_never_saved_on_the_desktop_path(self):
        alan = AlanStub()

        with mock.patch(
            "alan.desktop.credentials.save_provider_api_keys"
        ) as save_keys:
            response = _chat_response(
                "OpenAI API key: sk-proj-012345678901234567890123", alan
            )

        self.assertTrue(response["sensitive"])
        self.assertIn("OpenAI", response["reply"])
        self.assertIn("free-models only", response["reply"])
        self.assertNotIn("sk-proj-", json.dumps(response))
        save_keys.assert_not_called()
        self.assertEqual(alan.messages, [])

    def test_unknown_provider_key_is_withheld_and_never_saved(self):
        alan = AlanStub()

        with mock.patch(
            "alan.desktop.credentials.save_provider_api_keys"
        ) as save_keys:
            response = _chat_response(
                "API key: sk-12345678901234567890", alan
            )

        self.assertTrue(response["sensitive"])
        self.assertIn("could not identify", response["reply"])
        save_keys.assert_not_called()
        self.assertEqual(alan.messages, [])

    def test_provider_setup_prompt_describes_direct_setup_not_settings(self):
        alan = AlanStub()

        response = _chat_response(
            "If I provide you API keys can you integrate them into yourself and use them whenever needed?",
            alan,
        )

        self.assertIn("provider name and api key", response["reply"].lower())
        self.assertNotIn("Settings", response["reply"])
        self.assertEqual(alan.messages, [])

    def test_user_api_connection_request_is_not_forwarded_to_model(self):
        alan = AlanStub()

        response = _chat_response(
            "hey, i wanna connect some API to you can you do that if i provide "
            "some API s and set that up so you can use them and make it usable ?",
            alan,
        )

        self.assertIn("provider name and API key", response["reply"])
        self.assertEqual(alan.messages, [])

    def test_chat_endpoint_saves_supported_key_without_forwarding_it(self):
        alan = AlanStub()
        prior_alan = NeonHandler.alan
        server = ThreadingHTTPServer(("127.0.0.1", 0), NeonHandler)
        NeonHandler.alan = alan
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = Request(
                f"http://127.0.0.1:{server.server_port}/api/chat",
                data=json.dumps({
                    "message": "Groq API key: "
                    "gsk_012345678901234567890123"
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with mock.patch(
                "alan.desktop.credentials.save_provider_api_keys"
            ) as save_keys, mock.patch(
                "alan.desktop.neon_server._reinit_alan",
                return_value=(True, ""),
            ) as reinit:
                with urlopen(request, timeout=5) as response:
                    result = json.loads(response.read().decode("utf-8"))

            self.assertTrue(result["sensitive"])
            self.assertNotIn("gsk_0123", json.dumps(result))
            self.assertEqual(alan.messages, [])
            save_keys.assert_called_once_with({
                "groq": "gsk_012345678901234567890123"
            })
            reinit.assert_called_once()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            NeonHandler.alan = prior_alan

    def test_regular_chat_still_reaches_alan(self):
        alan = AlanStub()

        response = _chat_response("Hello", alan)

        self.assertEqual(response["reply"], "reply")
        self.assertEqual(alan.messages, ["Hello"])

    def test_paid_openrouter_slug_is_refused_not_silently_saved(self):
        alan = AlanStub()
        key = "sk-or-v1-" + "b" * 48

        with mock.patch(
            "alan.desktop.credentials.save_provider_api_keys"
        ) as save_keys:
            response = _chat_response(
                f"{key} model mistralai/mistral-large", alan
            )

        self.assertTrue(response["sensitive"])
        self.assertIn(":free", response["reply"])
        self.assertIn("Nothing was saved", response["reply"])
        self.assertNotIn(key, json.dumps(response))
        save_keys.assert_not_called()
        self.assertEqual(alan.messages, [])

    def test_search_api_key_is_wired_into_web_search_not_the_model(self):
        alan = AlanStub()
        with mock.patch("alan.provider_setup._verify_service", return_value=(True, "a test search returned 1 result")), \
                mock.patch("alan.provider_setup._save_env", return_value={"ok": True}) as save_env, \
                mock.patch("alan.provider_setup.reload_internet", return_value="ready (Tavily web search)"):
            response = _chat_response(
                "tvly-dev-0123456789abcdef add this tivly API", alan
            )

        self.assertTrue(response["sensitive"])
        self.assertIn("web search", response["reply"])
        self.assertIn("web.search", response["reply"])
        save_env.assert_called_once()
        self.assertEqual(save_env.call_args[0][0], "TAVILY_API_KEY")
        self.assertEqual(alan.messages, [], "a key must never reach the model")

    def test_unwired_service_key_is_refused_rather_than_dropped_in_a_file(self):
        alan = AlanStub()
        response = _chat_response("here is my jina_0123456789abcdefghijklmnop key", alan)

        self.assertTrue(response["sensitive"])
        self.assertIn("no backend wired", response["reply"])
        self.assertEqual(alan.messages, [])

    def test_custom_provider_api_key_is_not_returned(self):
        public = _public_custom_provider({
            "name": "custom",
            "api_key": "do-not-return",
            "model": "model",
        })

        self.assertNotIn("api_key", public)
        self.assertTrue(public["has_key"])

    def test_provider_key_save_updates_environment_and_local_env_file(self):
        import alan.config as config

        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir)
            env_file = config_dir / ".env"
            previous = os.environ.get("OPENAI_API_KEY")
            try:
                with mock.patch.object(config, "CONFIG_DIR", config_dir), \
                        mock.patch.object(config, "ENV_FILE", env_file):
                    self.assertTrue(save_provider_api_keys({"openai": "unit-test-key"}))
                self.assertIn("unit-test-key", env_file.read_text(encoding="utf-8"))
                self.assertEqual(os.environ["OPENAI_API_KEY"], "unit-test-key")
            finally:
                if previous is None:
                    os.environ.pop("OPENAI_API_KEY", None)
                else:
                    os.environ["OPENAI_API_KEY"] = previous

    def test_custom_provider_keys_are_kept_out_of_provider_json(self):
        provider_name = "test-provider"
        env_name = _custom_provider_env(provider_name)
        previous = os.environ.get(env_name)
        with tempfile.TemporaryDirectory() as temp_dir:
            config_dir = Path(temp_dir)
            env_file = config_dir / ".env"
            providers_file = config_dir / "custom_providers.json"
            try:
                with mock.patch("alan.config.CONFIG_DIR", config_dir), \
                        mock.patch("alan.config.ENV_FILE", env_file), \
                        mock.patch("alan.config.CUSTOM_PROVIDERS_FILE", providers_file):
                    save_custom_providers([{
                        "name": provider_name,
                        "api_key": "custom-test-secret",
                    }])
                    stored = json.loads(providers_file.read_text(encoding="utf-8"))
                    self.assertNotIn("api_key", stored[0])
                    self.assertEqual(os.environ[env_name], "custom-test-secret")
                    self.assertEqual(load_custom_providers()[0]["api_key"], "custom-test-secret")
                    save_custom_providers([])
                    self.assertNotIn(env_name, os.environ)
            finally:
                if previous is not None:
                    os.environ[env_name] = previous


class ProviderSetupParsingTest(unittest.TestCase):
    """A key names its vendor; a model id does not name the provider."""

    def test_nvapi_key_with_an_openai_model_stays_with_nvidia(self):
        text = (
            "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 "
            "add this api https://integrate.api.nvidia.com/v1 "
            "model openai/gpt-oss-20b provider nvidia-gpt-oss priority 0"
        )
        cand = _parse(text, _find_key(text))

        self.assertEqual(cand.provider, "nvidia-gpt-oss")
        self.assertEqual(cand.model, "openai/gpt-oss-20b")
        self.assertEqual(cand.base_url, "https://integrate.api.nvidia.com/v1")
        self.assertEqual(cand.priority, 0, "an explicit priority must be honoured")
        self.assertEqual(cand.label, "NVIDIA GPT OSS")

    def test_bare_nvapi_key_is_not_mistaken_for_openai(self):
        key = "nvapi-" + "a" * 40
        cand = _parse(f"{key} model openai/gpt-oss-20b", key)

        self.assertNotEqual(cand.provider, "openai")
        self.assertIn("nvidia", cand.provider)
        self.assertIn("nvidia", cand.base_url)

    def test_openrouter_key_with_a_vendor_model_uses_the_key_vendor(self):
        key = "sk-or-v1-" + "b" * 48
        cand = _parse(f"{key} model deepseek/deepseek-chat", key)

        self.assertEqual(cand.provider, "openrouter")
        self.assertEqual(cand.base_url, "https://openrouter.ai/api/v1")

    def test_named_variant_inherits_the_endpoint_from_its_key(self):
        text = (
            "nvapi-" + "c" * 40 + " provider nvidia-nemotron-super "
            "model nvidia/nemotron-3.5-super-vl-120b-a12b priority 0"
        )
        cand = _parse(text, _find_key(text))

        self.assertEqual(cand.provider, "nvidia-nemotron-super")
        self.assertEqual(cand.label, "NVIDIA Nemotron Super")
        self.assertEqual(
            cand.base_url, "https://integrate.api.nvidia.com/v1",
            "a name with no preset must still get its vendor's endpoint",
        )
        self.assertEqual(cand.model, "nvidia/nemotron-3.5-super-vl-120b-a12b")

    def test_hyphenated_custom_name_is_not_read_as_a_local_model(self):
        cand = _parse(
            "abcdefghijklmnopqrstuvwxyz012345 provider my-local "
            "https://example.test/v1 model foo/bar",
            "abcdefghijklmnopqrstuvwxyz012345",
        )

        self.assertEqual(cand.provider, "my-local")
        self.assertNotEqual(cand.provider, "ollama-local")


class ProviderVerificationMessageTest(unittest.TestCase):
    """A refused key and an unfunded account are different problems."""

    class _SDKError(Exception):
        def __init__(self, message, status_code=None):
            super().__init__(message)
            self.status_code = status_code

    def _probe(self, exc, base_url="https://api.example.com/v1"):
        client = mock.MagicMock()
        client.chat.completions.create.side_effect = exc
        with mock.patch("openai.OpenAI", return_value=client):
            return _probe_completion(base_url, "test-key", "test-model")

    def test_unfunded_team_is_not_reported_as_a_bad_key(self):
        exc = self._SDKError(
            "Your newly created team doesn't have any credits or licenses yet.",
            status_code=403,
        )
        ok, note, network = self._probe(exc)

        self.assertFalse(ok)
        self.assertFalse(network)
        self.assertIn("no credits or licenses", note)
        self.assertNotIn("rejected", note)

    def test_plain_403_still_reads_as_a_rejected_key(self):
        ok, note, _network = self._probe(self._SDKError("forbidden", status_code=403))

        self.assertFalse(ok)
        self.assertIn("rejected", note)

    def test_402_names_the_vendor_that_needs_credits(self):
        exc = self._SDKError("Insufficient credits", status_code=402)

        _ok, openrouter_note, _ = self._probe(
            exc, base_url="https://openrouter.ai/api/v1"
        )
        _ok, hf_note, _ = self._probe(
            exc, base_url="https://router.huggingface.co/v1"
        )

        self.assertIn("openrouter.ai/settings/credits", openrouter_note)
        self.assertIn("huggingface.co/settings/billing", hf_note)

        _ok, deepseek_note, _ = self._probe(
            exc, base_url="https://api.deepseek.com/v1"
        )
        self.assertIn("platform.deepseek.com/top_up", deepseek_note)

        _ok, minimax_note, _ = self._probe(
            exc, base_url="https://api.minimax.io/v1"
        )
        self.assertIn("balance is empty", minimax_note)

    def test_a_retired_model_is_not_reported_as_a_missing_endpoint(self):
        exc = type("NotFoundError", (Exception,), {})(
            'The model "MiniMax-M2" is no longer available. (2069)'
        )
        exc.status_code = 404
        ok, note, _network = self._probe(exc, base_url="https://api.minimax.io/v1")

        self.assertFalse(ok)
        self.assertIn("retired", note)


class FreeModelsOnlyTest(unittest.TestCase):
    """Paid vendors are not configurable; a paste for one is refused by name."""

    PAID = (
        "huggingface",
        "xai",
        "deepseek",
        "minimax",
        "openai",
        "anthropic",
        "mistral",
        "moonshot",
        "qwen",
        "together",
        "fireworks",
        "cerebras",
        "sambanova",
        "zai-glm",
        "opencode-zen",
    )

    def setUp(self):
        from alan import provider_setup

        provider_setup._PENDING.clear()

    def test_only_free_presets_aliases_and_hosts_survive(self):
        self.assertEqual(
            set(PRESETS),
            {"nvidia-nemotron", "openrouter", "groq", "ollama-local"},
        )
        for name in self.PAID:
            self.assertNotIn(name, PRESETS, f"{name} is paid and must not be a preset")
            self.assertNotIn(name, ALIASES.values())
            self.assertNotIn(name, [target for _host, target in HOSTS])

        for service in ("tavily", "jina"):
            self.assertIn(service, ALIASES.values(), "tool keys are not chat models")

    def test_a_paid_key_is_refused_before_anything_is_saved(self):
        alan = AlanStub()
        key = "xai-" + "a" * 40

        with mock.patch("alan.provider_setup.save_custom_providers") as save:
            reply = maybe_handle(alan, f"{key} add this provider")

        self.assertIn("xAI (Grok)", reply)
        self.assertIn("Nothing was saved", reply)
        self.assertIn("free-models only", reply)
        save.assert_not_called()
        self.assertEqual(alan.messages, [], "a key must not reach the model")

    def test_a_paid_provider_name_is_refused_without_a_key(self):
        reply = maybe_handle(AlanStub(), "add a deepseek api provider")

        self.assertIn("DeepSeek", reply)
        self.assertIn("Nothing was saved", reply)

    def test_a_paid_host_is_refused_even_when_the_name_is_unclear(self):
        text = (
            "abcdefghijklmnopqrstuvwxyz012345 add this "
            "https://api.together.xyz/v1 model mixtral-8x7b"
        )
        cand = _parse(text, _find_key(text))

        self.assertEqual(_paid_vendor(cand, text), "Together AI")

    def test_free_routes_are_not_refused(self):
        cases = (
            ("nvapi-" + "b" * 40, "nvidia/nemotron-3-ultra-550b-a55b", ""),
            (
                "nvapi-" + "b" * 40,
                "openai/gpt-oss-20b",
                "",
                "a free NVIDIA key serving an OpenAI-namespaced model",
            ),
            (
                "sk-or-v1-" + "c" * 48,
                "qwen/qwen3.8-27b:free",
                "",
                "OpenRouter's free pool may serve a paid vendor's model",
            ),
        )
        for key, model, expected, *why in cases:
            cand = _parse(f"{key} model {model}", key)
            self.assertEqual(_paid_vendor(cand, model), expected, *why)

    def test_a_local_runtime_may_serve_a_paid_vendors_weights(self):
        text = (
            "abcdefghijklmnopqrstuvwxyz012345 provider vllm "
            "https://127.0.0.1:8000/v1 model qwen2.5-coder-7b"
        )
        cand = _parse(text, _find_key(text))

        self.assertEqual(
            _paid_vendor(cand, text), "",
            "Qwen weights on a local server do not need a DashScope account",
        )

    def test_openrouter_requires_the_free_suffix(self):
        cand = Candidate(
            provider="openrouter",
            label="OpenRouter",
            base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-v1-" + "d" * 48,
            model="mistralai/mistral-large",
        )
        with mock.patch("alan.provider_setup._verify") as verify:
            reply = _finish(AlanStub(), cand)

        self.assertIn(":free", reply)
        self.assertIn("Nothing was saved", reply)
        verify.assert_not_called()

    def test_the_pending_path_cannot_smuggle_a_paid_candidate(self):
        cand = Candidate(
            provider="huggingface",
            label="Hugging Face",
            base_url="https://router.huggingface.co/v1",
            api_key="hf_" + "e" * 30,
            model="meta-llama/Llama-3.3-70B-Instruct",
        )
        with mock.patch("alan.provider_setup._verify") as verify:
            reply = _finish(AlanStub(), cand)

        self.assertIn("Hugging Face", reply)
        self.assertIn("Nothing was saved", reply)
        verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
