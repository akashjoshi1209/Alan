from __future__ import annotations

import os
import re

from ..interfaces.types import tools_disallowed

_API_KEY_PATTERNS = (
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9_-]{16,}|"
        r"AIza[A-Za-z0-9_-]{30,}|hf_[A-Za-z0-9]{16,}|"
        r"tvly-[A-Za-z0-9_-]{16,}|jina_[A-Za-z0-9]{16,}|"
        r"nvapi-[A-Za-z0-9_-]{16,}|xai-[A-Za-z0-9_-]{16,}|"
        r"pplx-[A-Za-z0-9]{16,}|csk-[A-Za-z0-9]{16,}|"
        r"gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
    ),
    re.compile(
        r"\b(?:api[_ -]?key|access[_ -]?token|secret|bearer)\b"
        r".{0,32}['\"]?[A-Za-z0-9._~+/-]{12,}",
        re.I,
    ),
)


def looks_like_api_key(text: str) -> bool:
    return any(pattern.search(text) for pattern in _API_KEY_PATTERNS)


def provider_setup_requested(text: str) -> bool:
    """Check if the user explicitly wants to set up a provider.

    Only trigger on explicit configuration commands, not normal conversation.
    Phrases like 'set up', 'configure', 'add key' etc. combined with
    provider-specific targets. Normal conversation containing these words
    should not activate the configuration workflow.

    Negation is respected: "do not use provider setup" must not trigger.
    Action words and config targets must appear in the same sentence.
    """
    # Negation detection: if the user explicitly says NOT to set up a
    # provider anywhere in the text, never trigger provider setup.
    # Covers patterns like "do not use provider setup", "never configure
    # provider", "no provider setup".
    _NEGATION = re.compile(
        r"\b(?:do\s+not|don't|never|no\s+provider)\b[^.?!]{0,80}?\bprovider\b",
        re.I,
    )
    if _NEGATION.search(text) or tools_disallowed(text):
        return False

    # Explicit action phrases for configuration.
    explicit_actions = [
        r"\bset\s+up\b",
        r"\bconfigure\b",
        r"\badd\b",
        r"\bnew\b",
        r"\bset\b",
        r"\bchange\b",
        r"\bupdate\b",
        r"\bremove\b",
        r"\bdis(?:able|able)\b",
        r"\buse\b",
    ]

    # Config targets: provider-related words that must appear in the same
    # sentence as an action word to count as a setup request.
    config_targets = [
        r"\bapi\b",
        r"\bkey\b",
        r"\bprovider\b",
        r"\bmodel\b",
    ]

    # Check sentence by sentence: an action word and a config target must
    # appear in the same sentence for this to be a provider setup request.
    # This prevents false positives where "use" appears in one sentence
    # and "provider" appears in another (e.g. a file path).
    sentences = re.split(r'[.?!]+', text)
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue

        has_action = any(
            re.search(pattern, sentence, re.I) for pattern in explicit_actions
        )
        if not has_action:
            continue

        has_target = any(
            re.search(pattern, sentence, re.I) for pattern in config_targets
        )
        if has_action and has_target:
            return True

    return False


def _extract_provider(text: str, key: str) -> str | None:
    # Free backends only. Paid built-ins (OpenAI, Anthropic) are deliberately
    # absent: if one of their keys somehow reaches this legacy path it is
    # reported as unidentified and never written to config/.env.
    aliases = {
        "groq": ("groq",),
        "openrouter": ("openrouter", "open router"),
    }
    for provider, names in aliases.items():
        if any(re.search(rf"\b{re.escape(name)}\b", text, re.I) for name in names):
            return provider
    if key.startswith("gsk_"):
        return "groq"
    if key.startswith("sk-or-v1-"):
        return "openrouter"
    return None


def configure_provider_from_message(text: str) -> dict | None:
    if not looks_like_api_key(text):
        return None

    match = re.search(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9_-]{16,}|"
        r"AIza[A-Za-z0-9_-]{30,}|hf_[A-Za-z0-9]{16,}|"
        r"gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,})\b",
        text,
    )
    if match is None:
        match = re.search(
            r"\b(?:api[_ -]?key|access[_ -]?token|secret|bearer)\b"
            r"\s*(?:is|:|=)?\s*['\"]?([A-Za-z0-9._~+/-]{12,})",
            text,
            re.I,
        )
        key = match.group(1).rstrip(".,;:") if match else ""
    else:
        key = match.group(0)

    provider = _extract_provider(text, key)
    if not key:
        message = "I detected a credential, but could not safely read it. Please send the provider name and key again."
    elif provider is None:
        message = "I detected the key but could not identify its provider. Send the provider name with the key; I will keep it out of chat history."
    else:
        try:
            save_provider_api_keys({provider: key})
        except Exception as exc:
            return {
                "reply": f"Could not save the {provider} key locally ({type(exc).__name__}). It was not sent to the model.",
                "sensitive": True,
            }
        return {
            "reply": f"{provider.title()} is configured locally and ready for Alan to use. The key was not sent to the model.",
            "sensitive": True,
            "configured": True,
        }
    return {"reply": message, "sensitive": True}


def save_provider_api_keys(provider_keys: dict[str, str]) -> bool:
    from dotenv import set_key

    from alan.config import API_KEY_ENV, CONFIG_DIR, ENV_FILE

    if not isinstance(provider_keys, dict):
        raise ValueError("provider_keys must be an object")
    entries = []
    for name, value in provider_keys.items():
        env_name = API_KEY_ENV.get(name)
        if not env_name:
            raise ValueError(f"Unknown API provider: {name}")
        if not isinstance(value, str):
            raise ValueError(f"API key for {name} must be a string")
        key = value.strip()
        if key:
            entries.append((env_name, key))
    if not entries:
        return False

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    for env_name, key in entries:
        set_key(str(ENV_FILE), env_name, key, quote_mode="always")
        os.environ[env_name] = key
    return True
