"""Set up an OpenAI-compatible API provider from a chat sentence.

The desktop chat loop calls :func:`maybe_handle` before the normal model
path. A message that carries an API key -- or plainly asks to add a provider
-- is answered here instead: it is parsed, completed from a preset, verified
against the endpoint, saved to ``config/custom_providers.json`` and made live
by rebuilding the model router in place. No restart, and no conversation
reset.

Everything here is deterministic on purpose. The router decides which model
answers, so the code that changes the router must not itself be a model call.

This install is free-models only: NVIDIA NIM, Groq, OpenRouter's ``:free`` pool
and local Ollama are configurable; a key for a vendor that invoices is identified
and refused (:data:`_PAID_VENDORS`), never saved.
"""

from __future__ import annotations

import json
import re
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .config import (
    load_custom_providers,
    normalize_categories,
    normalize_model_capabilities,
    save_custom_providers,
)
from .interfaces.types import tools_disallowed

#: Known OpenAI-compatible endpoints. ``model`` is the default used when the
#: user names the provider but not a model; empty means "must be asked for".
#:
#: FREE MODELS ONLY. Every entry here answers without a card or a top-up:
#: NVIDIA's NIM catalogue, Groq's free tier, OpenRouter's ":free" pool and a
#: local Ollama. Paid vendors are deliberately absent from ``PRESETS``,
#: ``ALIASES`` and ``HOSTS``; they are named in :data:`_PAID_VENDORS` instead, so
#: a pasted key for one is recognised and refused rather than silently wired.
#: Adding a vendor back here re-opens the spend path -- do not, unless it has a
#: genuinely free tier.
PRESETS: dict[str, dict[str, str]] = {
    "nvidia-nemotron": {
        "label": "NVIDIA (Nemotron)",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "nvidia/nemotron-3-ultra-550b-a55b",
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        # Empty on purpose: the model must be chosen, and it must carry ":free".
        "model": "",
    },
    "groq": {
        "label": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
    },
    "ollama-local": {
        "label": "Ollama (local)",
        "base_url": "http://localhost:11434/v1",
        "model": "",
    },
}

#: How people actually say the provider's name. The value must exist in
#: :data:`PRESETS`. Paid vendors are intentionally missing: their names are in
#: :data:`_PAID_VENDORS`, which is what turns a paste into a refusal.
ALIASES: dict[str, str] = {
    "nvidia": "nvidia-nemotron",
    "nemotron": "nvidia-nemotron",
    "nvidia nemotron": "nvidia-nemotron",
    "openrouter": "openrouter",
    "open router": "openrouter",
    "groq": "groq",
    "ollama": "ollama-local",
    "local": "ollama-local",
    "tavily": "tavily",
    "tivly": "tavily",
    "tavily api": "tavily",
    "jina": "jina",
}

#: Hosts that identify a provider without one being named.
HOSTS: tuple[tuple[str, str], ...] = (
    ("integrate.api.nvidia.com", "nvidia-nemotron"),
    ("openrouter.ai", "openrouter"),
    ("api.groq.com", "groq"),
    ("localhost:11434", "ollama-local"),
    ("127.0.0.1:11434", "ollama-local"),
)

_INTENT = re.compile(
    r"\b(?:add|set\s?up|setup|configure|connect|register|integrate|install|save|enable)\b"
    r"[^\n]{0,70}\b(?:api|provider|key|endpoint|model)\b"
    r"|\b(?:api|provider|key|endpoint)\b[^\n]{0,70}\b(?:add|set\s?up|setup|configure|connect|register)\b"
    r"|\bhere(?:'s| is| are)\b[^\n]{0,40}\b(?:api|key)\b"
    r"|\bi\s+(?:have|got)\b[^\n]{0,30}\b(?:api|key)\b",
    re.I,
)

_REMOVE = re.compile(
    r"\b(?:remove|delete|drop|forget|uninstall|disconnect)\b[^\n]{0,40}\bprovider\b"
    r"|\bprovider\b[^\n]{0,40}\b(?:remove|delete|drop|forget|uninstall|disconnect)\b",
    re.I,
)

_LIST = re.compile(
    r"\b(?:which|what|list|show|display)\b[^\n]{0,40}\b(?:api\s+)?(?:providers?|apis?|backends?|models?)\b",
    re.I,
)

_KEY_PATTERNS = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(
        r"\b(?:xai-[A-Za-z0-9]{16,}|gsk_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{20,}"
        r"|nvapi-[A-Za-z0-9_\-]{20,}|pplx-[A-Za-z0-9]{20,}|csk-[A-Za-z0-9]{20,}"
        r"|tvly-[A-Za-z0-9_\-]{16,}|jina_[A-Za-z0-9]{16,})"
    ),
    re.compile(r"\b[A-Za-z0-9]{8,}\.[A-Za-z0-9]{8,}\b"),
    re.compile(r"\b[A-Za-z0-9_\-]{32,}\b"),
)

_URL = re.compile(r"https?://[^\s\"'`,;)]+", re.I)
_MODEL = re.compile(
    r"\bmodel(?:\s*(?:id|name))?\s*(?:[:=]|\bis\b)\s*[`\"']?"
    r"([A-Za-z0-9][A-Za-z0-9._:\-/]{1,90})"
    r"|\bmodel\s+(?:id\s+)?([A-Za-z0-9][A-Za-z0-9._:\-/]{1,90})",
    re.I,
)
_PROVIDER = re.compile(
    r"\bprovider(?:\s*name)?\s*(?:[:=]|\bis\b|called)\s*[`\"']?"
    r"([A-Za-z0-9._\-]+(?:\s+[A-Za-z0-9._\-]+)?)"
    # "add this ... provider nvidia-gpt-oss" -- the separator is optional in
    # ordinary English, but "provider key" / "provider model" are nouns, not
    # names.
    r"|\bprovider(?:\s*name)?\s+"
    r"(?!(?:key|keys|name|names|api|apis|model|models|url|endpoint|token|"
    r"setup|settings|called|named|is)\b)"
    r"([`\"']?[A-Za-z0-9][A-Za-z0-9._\-]{1,40})",
    re.I,
)
#: ``priority 0`` in the message. Lower wins; -1 (the default) outranks every
#: built-in, which is what "make this the one that answers" means.
_PRIORITY = re.compile(r"\bpriority\s*[:=]?\s*(-?\d{1,3})\b", re.I)
_FOR = re.compile(r"\b(?:for|from|on|using)\s+([A-Za-z0-9._\- ]{2,28})", re.I)

_MODEL_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\-/]{1,90}")
_NOT_MODELS = {
    "yes", "no", "ok", "okay", "sure", "thanks", "thank", "hi", "hello",
    "great", "done", "please", "the", "this", "that", "it", "and", "but",
}


#: Key prefixes that identify a vendor before any name is read. Longest first.
#: The paid prefixes stay here on purpose: they are how a pasted key is
#: *identified*, so the refusal can name the vendor instead of asking for a
#: base URL. Identification is not configuration.
_KEY_VENDORS: tuple[tuple[str, str], ...] = (
    ("sk-or-v1-", "openrouter"),
    ("sk-proj-", "openai"),
    ("sk-svcacct-", "openai"),
    ("gsk_", "groq"),
    ("hf_", "huggingface"),
    ("xai-", "xai"),
    ("nvapi-", "nvidia-nemotron"),
    ("tvly-", "tavily"),
    ("jina_", "jina"),
)

# -- free-only gate -------------------------------------------------------
#: Providers whose name starts with one of these is allowed to be configured.
#: Variants inherit the vendor ("nvidia-gpt-oss", "groq-allam", "omniroute-glm"),
#: which is why this is a prefix test rather than an exact set.
FREE_PROVIDERS: tuple[str, ...] = (
    "nvidia",
    "nemotron",
    "groq",
    "openrouter",
    "omniroute",
    "ollama",
    "local",
)

#: Vendors that invoice, meter, or require a card / top-up. They are named here
#: only so a pasted key can be recognised and refused with a useful message --
#: none of them can be configured. Keys are matched before this table is read.
_PAID_VENDORS: dict[str, str] = {
    "huggingface": "Hugging Face",
    "hugging face": "Hugging Face",
    "hugging-face": "Hugging Face",
    "hf": "Hugging Face",
    "xai": "xAI (Grok)",
    "x.ai": "xAI (Grok)",
    "x-ai": "xAI (Grok)",
    "grok": "xAI (Grok)",
    "deepseek": "DeepSeek",
    "deep seek": "DeepSeek",
    "minimax": "MiniMax",
    "mini max": "MiniMax",
    "openai": "OpenAI",
    "open ai": "OpenAI",
    "anthropic": "Anthropic",
    "claude": "Anthropic",
    "mistral": "Mistral",
    "moonshot": "Moonshot (Kimi)",
    "kimi": "Moonshot (Kimi)",
    "qwen": "Alibaba Qwen (DashScope)",
    "dashscope": "Alibaba Qwen (DashScope)",
    "together": "Together AI",
    "together ai": "Together AI",
    "together-ai": "Together AI",
    "fireworks": "Fireworks AI",
    "fireworks ai": "Fireworks AI",
    "fireworks-ai": "Fireworks AI",
    "cerebras": "Cerebras",
    "sambanova": "SambaNova",
    "zai": "Z.ai (GLM)",
    "z.ai": "Z.ai (GLM)",
    "zai-glm": "Z.ai (GLM)",
    "zhipu": "Z.ai (GLM)",
    "glm": "Z.ai (GLM)",
    "opencode": "OpenCode Zen",
    "open code": "OpenCode Zen",
    "opencode-zen": "OpenCode Zen",
    "google": "Google (Gemini)",
    "gemini": "Google (Gemini)",
    "perplexity": "Perplexity",
}

#: Hosts belonging to those vendors. Matched as substrings of the base URL.
_PAID_HOSTS: tuple[tuple[str, str], ...] = (
    ("huggingface.co", "Hugging Face"),
    ("api.x.ai", "xAI (Grok)"),
    ("api.deepseek.com", "DeepSeek"),
    ("api.minimax", "MiniMax"),
    ("api.z.ai", "Z.ai (GLM)"),
    ("open.bigmodel.cn", "Z.ai (GLM)"),
    ("opencode.ai", "OpenCode Zen"),
    ("api.openai.com", "OpenAI"),
    ("api.anthropic.com", "Anthropic"),
    ("api.together.xyz", "Together AI"),
    ("api.fireworks.ai", "Fireworks AI"),
    ("api.mistral.ai", "Mistral"),
    ("api.moonshot.", "Moonshot (Kimi)"),
    ("dashscope", "Alibaba Qwen (DashScope)"),
    ("api.cerebras.ai", "Cerebras"),
    ("api.sambanova.ai", "SambaNova"),
    ("generativelanguage.googleapis.com", "Google (Gemini)"),
    ("api.perplexity.ai", "Perplexity"),
)

#: Key prefixes that belong to a paid vendor. Kept even though those vendors
#: cannot be configured: the prefix is what lets Alan identify the key and
#: refuse it by name instead of asking for a base URL.
_PAID_PREFIXES: tuple[tuple[str, str], ...] = (
    ("sk-proj-", "OpenAI"),
    ("sk-svcacct-", "OpenAI"),
    ("sk-ant-", "Anthropic"),
    ("hf_", "Hugging Face"),
    ("xai-", "xAI (Grok)"),
    ("pplx-", "Perplexity"),
    ("csk-", "Cerebras"),
)

#: Model families that only exist behind a paid API. Checked *after* the free
#: providers, because a free gateway can legitimately serve a model whose vendor
#: also charges for it (OpenRouter's ":free" pool does exactly that).
_PAID_MODEL = re.compile(
    r"(?:^|/)(?:gpt-|o1\b|o3\b|o4\b|claude|grok-|gemini-|mistral|qwen|kimi|"
    r"moonshot|sonar)",
    re.I,
)

#: Providers Alan already configures through ``config/.env``. A bare key for one
#: of these is left to that path so the vendor's existing model choice stands.
_BUILTIN = frozenset({"openai", "anthropic", "groq", "openrouter", "ollama"})

#: Keys that are *not* chat models. Sending one to the model router would be a
#: category error -- a search key cannot answer a prompt -- so each is written
#: to ``config/.env`` and wired into the tool that actually uses it.
SERVICES: dict[str, dict[str, str]] = {
    "tavily": {
        "label": "Tavily",
        "kind": "web search",
        "env": "TAVILY_API_KEY",
        "use": "web.search",
    },
    "jina": {
        "label": "Jina Reader",
        "kind": "page reader",
        "env": "JINA_API_KEY",
        "use": "web.open",
    },
}

#: Services with a backend actually built. A key for anything else is stored
#: only if the user insists, so the reply never claims a capability that is not
#: there.
_WIRED_SERVICES = frozenset({"tavily"})


@dataclass
class Candidate:
    """What the message said about the provider, before presets fill gaps."""

    provider: str = ""
    label: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    priority: int = -1
    #: Explicit, operator-declared capability metadata. Never inferred from a
    #: provider or model name.
    categories: tuple[str, ...] = ()
    model_capabilities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)


#: The half-finished candidate, so the next message can answer the question we
#: just asked ("which model?") without repeating the key.
_PENDING: dict[str, object] = {}
_PENDING_TTL = 900.0


# -- public entry point ---------------------------------------------------


def maybe_handle(alan, text: str) -> str | None:
    """Answer a provider-setup message, or return ``None`` to use the model."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Provider inventory and setup are deterministic shortcuts that bypass the
    # planner's allow-list. They must stay silent on a turn that forbids tools.
    if tools_disallowed(raw):
        return None

    key = _find_key(raw)
    lowered = raw.lower()

    # A pasted key is a credential: identify its vendor from the prefix and
    # refuse paid vendors (or a non-:free OpenRouter model) even when the
    # message carries no explicit setup verb. Regular chat without a key still
    # requires an intent verb below.
    if key:
        candidate = _parse(raw, key)
        paid = _paid_vendor(candidate, raw)
        if paid:
            _PENDING.clear()
            return _refuse_paid(paid)
        if (
            candidate.provider == "openrouter"
            and candidate.model
            and not candidate.model.lower().endswith(":free")
        ):
            _PENDING.clear()
            return _refuse_openrouter_model(candidate.model)

    if _REMOVE.search(raw) and "provider" in lowered and not key:
        return _remove(alan, raw)

    if _LIST.search(raw) and not key and not _INTENT.search(raw):
        return _describe(alan)

    if _PENDING and (time.time() - float(_PENDING.get("at", 0.0))) < _PENDING_TTL:
        pending = _PENDING.get("candidate")
        if isinstance(pending, Candidate):
            if not key:
                token = raw.strip().strip("`\"'")
                if _is_model_token(token):
                    _PENDING.clear()
                    pending.model = token
                    return _finish(alan, pending)
                _PENDING.clear()
            elif pending.api_key == "" and _INTENT.search(raw) is False:
                # A bare key with a question already outstanding.
                _PENDING.clear()
                pending.api_key = key
                return _finish(alan, pending)
    elif _PENDING:
        _PENDING.clear()

    if not _INTENT.search(raw):
        return None

    candidate = _parse(raw, key)

    # Free models only. A key or sentence that targets a vendor which invoices
    # is refused here, by name, before anything is written to disk.
    paid = _paid_vendor(candidate, raw)
    if paid:
        _PENDING.clear()
        return _refuse_paid(paid)

    # A sentence that only *asks* for setup ("can you connect an API?") names no
    # provider and carries no key: let the older guidance answer it instead of
    # demanding a base URL the user has not been told they need.
    if not key and not candidate.provider and not candidate.base_url and not candidate.model:
        return None

    # A bare OpenRouter key is legitimate -- the built-in route is pinned to a
    # ":free" model in settings.toml. But when the message also names a model,
    # the legacy save path below would silently drop it; refuse a paid slug here
    # rather than let the user believe it was applied.
    if (
        candidate.provider == "openrouter"
        and candidate.model
        and not candidate.model.lower().endswith(":free")
    ):
        _PENDING.clear()
        return _refuse_openrouter_model(candidate.model)

    # A key for a provider Alan already configures through ``config/.env`` and
    # *no explicit endpoint* is left to the older path: that keeps the vendor's
    # configured model instead of guessing one from the message.
    if candidate.provider in _BUILTIN and not _URL.search(raw):
        return None

    return _finish(alan, candidate)


# -- parsing --------------------------------------------------------------


def _find_key(text: str) -> str:
    for pattern in _KEY_PATTERNS:
        for match in pattern.finditer(text):
            token = match.group(0)
            # A URL path segment is not a key; neither is a model slug.
            if "/" in token or token.lower().startswith("http"):
                continue
            # A Windows path component or directory name is not a key either:
            # backslash or colon inside the token means it is a path.
            if "\\" in token or ":" in token:
                continue
            # A token embedded in a path (preceded or followed by a path
            # separator) is a directory or file name, not an API key.
            start, end = match.start(), match.end()
            before = text[start - 1] if start > 0 else ""
            after = text[end] if end < len(text) else ""
            if (before and before in "\\/:") or (after and after in "\\/:"):
                continue
            return token
    return ""


_CATEGORIES_RE = re.compile(
    r"\bcategories?\s*[:=]\s*(\[[^\]]*\]|\{[^}]*\}|[A-Za-z][A-Za-z0-9_.,\-]*(?:\s*,\s*[A-Za-z][A-Za-z0-9_.,\-]*)*)",
    re.I,
)
_MODEL_CAPABILITIES_RE = re.compile(
    r"\bmodel_capabilities\s*[:=]\s*(\{[^{}]*\})",
    re.I,
)


def _parse_categories(text: str) -> tuple[str, ...]:
    """Read an explicit ``categories=...`` declaration only."""
    match = _CATEGORIES_RE.search(text or "")
    if not match:
        return ()
    raw = match.group(1).strip()
    if raw.startswith("[") or raw.startswith("{"):
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            return ()
        if isinstance(decoded, dict):
            raw = ",".join(str(k) for k, v in decoded.items() if v)
    else:
        raw = raw.strip("[]{}")
    return normalize_categories(
        part.strip() for part in raw.replace("|", ",").split(",")
    )


def _parse_model_capabilities(text: str) -> dict[str, tuple[str, ...]]:
    """Read an explicit, exact-match ``model_capabilities={...}`` declaration."""
    match = _MODEL_CAPABILITIES_RE.search(text or "")
    if not match:
        return {}
    try:
        decoded = json.loads(match.group(1))
    except (TypeError, ValueError):
        return {}
    return normalize_model_capabilities(decoded)


def _parse(text: str, key: str) -> Candidate:
    cand = Candidate(api_key=key)
    cand.categories = _parse_categories(text)
    cand.model_capabilities = _parse_model_capabilities(text)

    url = _URL.search(text)
    if url:
        cand.base_url = _clean_url(url.group(0))

    model = _find_model(text)
    if model:
        cand.model = model

    priority = _PRIORITY.search(text)
    if priority:
        cand.priority = int(priority.group(1))

    name = _named_provider(text)
    if not name and cand.base_url:
        name = _provider_from_host(cand.base_url)
    if name:
        cand.provider = name
        preset = PRESETS.get(name, {})
        cand.label = preset.get("label") or _pretty(name)
        if not cand.base_url:
            cand.base_url = preset.get("base_url", "")
        if not cand.model:
            cand.model = preset.get("model", "")

        # A name Alan has no preset for -- a variant like "nvidia-nemotron-super"
        # or "nvidia-gpt-oss" -- still inherits its vendor's endpoint from the
        # key, because the key is the thing that actually knows the host. Without
        # this the user is asked for a base URL they were never told they need.
        if not cand.base_url or not cand.model:
            for prefix, vendor in _KEY_VENDORS:
                if cand.api_key.startswith(prefix):
                    vendor_preset = PRESETS.get(vendor, {})
                    cand.base_url = cand.base_url or vendor_preset.get("base_url", "")
                    cand.model = cand.model or vendor_preset.get("model", "")
                    break

    if not cand.provider and cand.base_url:
        host = cand.base_url.split("//", 1)[-1].split("/", 1)[0]
        hostname = host.split(":")[0].lower()
        if hostname in {"localhost", "127.0.0.1", "0.0.0.0"}:
            cand.provider = "local-api"
        else:
            skip = {"www", "api", "router", "integrate", "com", "net", "org", "io", "ai", "co"}
            parts = [p for p in hostname.split(".") if p and p not in skip]
            cand.provider = _slug(parts[-1] if len(parts) > 1 else (parts[0] if parts else hostname))
        cand.label = "Local API" if cand.provider == "local-api" else _pretty(cand.provider)

    if not cand.provider and cand.api_key:
        # The key itself names the vendor. This has to be checked *before* the
        # model id, or a ``nvapi-`` key carrying ``openai/gpt-oss-20b`` would be
        # labelled ``openai`` and handed to the built-in ``.env`` path, where the
        # NVIDIA key is worthless.
        for prefix, name in _KEY_VENDORS:
            if cand.api_key.startswith(prefix):
                cand.provider = name
                preset = PRESETS.get(name, {})
                cand.label = preset.get("label") or _pretty(name)
                cand.base_url = cand.base_url or preset.get("base_url", "")
                cand.model = cand.model or preset.get("model", "")
                break

    if not cand.provider and cand.model:
        # The model id often carries the vendor ("deepseek-chat").
        cand.provider = _slug(cand.model.split("/", 1)[0].split(":", 1)[0])
        cand.label = _pretty(cand.provider)

    return cand


def _find_model(text: str) -> str:
    for match in _MODEL.finditer(text):
        token = _clean_model(match.group(1) or match.group(2) or "")
        if _plausible_model(token):
            return token
    return ""


def _plausible_model(token: str) -> bool:
    """A model id almost always carries a version marker; a plain word does not."""
    if not token or token.lower() in _NOT_MODELS:
        return False
    return bool(re.search(r"[-.:/]", token) or re.search(r"\d", token))


def _named_provider(text: str) -> str:
    # Everything below scans a copy with the key, the endpoint and the model id
    # removed: ``openai/gpt-oss-20b`` is a model, not a claim that the provider
    # is OpenAI, and ``https://integrate.api.nvidia.com/v1`` is an endpoint, not
    # an alias. Either one leaking into the alias scan used to mislabel the
    # provider (an NVIDIA key sent down the OpenAI path).
    scrubbed = _URL.sub(" ", text)
    for pattern in _KEY_PATTERNS:
        scrubbed = pattern.sub(" ", scrubbed)
    model = _find_model(text)
    if model:
        scrubbed = scrubbed.replace(model, " ")
    scrubbed = re.sub(
        r"[A-Za-z0-9][A-Za-z0-9._:\-]*/[A-Za-z0-9][A-Za-z0-9._:\-]*", " ", scrubbed
    )

    match = _PROVIDER.search(scrubbed)
    if match:
        raw = _clean_name(match.group(1) or match.group(2) or "")
        hit = _lookup_alias(raw)
        if hit:
            return hit
        # "provider is acme" is a legitimate custom name.
        if raw and not raw.lower().startswith(("the", "a ", "an ")):
            return _slug(raw)

    for match in _FOR.finditer(scrubbed):
        raw = _clean_name(match.group(1))
        hit = _lookup_alias(raw)
        if hit:
            return hit

    lowered = scrubbed.lower()
    # Longest alias first so "hugging face" wins over "hf". The boundaries are
    # hyphen-aware so a custom name like "my-local" is not an Ollama request.
    for alias in sorted(ALIASES, key=len, reverse=True):
        if re.search(
            rf"(?<![A-Za-z0-9_\-]){re.escape(alias)}(?![A-Za-z0-9_\-])", lowered
        ):
            return ALIASES[alias]
    return ""


def _lookup_alias(raw: str) -> str:
    key = raw.strip().lower()
    if key in ALIASES:
        return ALIASES[key]
    key = key.replace("_", " ").replace("-", " ")
    key = re.sub(r"\s+", " ", key)
    return ALIASES.get(key, "")


def _provider_from_host(base_url: str) -> str:
    lowered = base_url.lower()
    for needle, name in HOSTS:
        if needle in lowered:
            return name
    return ""


def _clean_url(value: str) -> str:
    url = value.rstrip(".,;:!?)]}\"'")
    for suffix in ("/chat/completions", "/completions", "/models"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)]
    return url.rstrip("/")


def _clean_model(value: str) -> str:
    return value.strip().strip("`\"'").rstrip(".,;:)")


def _clean_name(value: str) -> str:
    name = value.strip().strip("`\"'").rstrip(".,;:")
    return re.sub(r"\s+(?:and|with|using|key|api|model)\b.*$", "", name, flags=re.I).strip()


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug[:40]


_PRETTY_WORDS = {
    "ai": "AI",
    "api": "API",
    "glm": "GLM",
    "gpt": "GPT",
    "nvidia": "NVIDIA",
    "oss": "OSS",
    "vl": "VL",
    "xai": "xAI",
    "zai": "Z.ai",
}


def _pretty(name: str) -> str:
    """``nvidia-gpt-oss`` -> ``NVIDIA GPT OSS`` for places a label is shown."""
    words = [w for w in re.split(r"[-_\s]+", name.strip()) if w]
    return " ".join(_PRETTY_WORDS.get(w.lower(), w.capitalize()) for w in words)


def _is_model_token(token: str) -> bool:
    if not token or len(token) > 90 or token.lower() in _NOT_MODELS:
        return False
    return bool(_MODEL_TOKEN.fullmatch(token))


def _paid_vendor(cand: Candidate, text: str = "") -> str:
    """Name the paid vendor this candidate targets, or ``""`` when it is free.

    Resolution follows the parser: an explicitly free provider wins first, then
    the provider name, the endpoint host, the key prefix, the model family, and
    finally the vendor words left in the sentence. Checking the free provider
    first matters -- OpenRouter's ``:free`` pool legitimately serves models whose
    vendors (Qwen, Mistral, DeepSeek) would charge for them directly.
    """
    provider = (cand.provider or "").strip().lower()
    if provider and provider.startswith(FREE_PROVIDERS):
        return ""
    if provider in _PAID_VENDORS:
        return _PAID_VENDORS[provider]

    base_url = (cand.base_url or "").lower()
    for needle, label in _PAID_HOSTS:
        if needle in base_url:
            return label

    api_key = cand.api_key or ""
    for prefix, label in _PAID_PREFIXES:
        if api_key.startswith(prefix):
            return label

    # A model name alone does not decide it: local runtimes (Ollama, vLLM) serve
    # Qwen and Mistral weights without any vendor account. Only the model family
    # is suspicious when the endpoint is remote.
    local = any(
        host in base_url for host in ("localhost", "127.0.0.1", "0.0.0.0")
    )
    model = (cand.model or "").lower()
    match = None if local else _PAID_MODEL.search(model)
    if match:
        token = match.group(0).lstrip("/").lower()
        if token.startswith(("gpt-", "o1", "o3", "o4")):
            return "OpenAI"
        if token.startswith("claude"):
            return "Anthropic"
        if token.startswith("grok-"):
            return "xAI (Grok)"
        if token.startswith("gemini-"):
            return "Google (Gemini)"
        if token.startswith("mistral"):
            return "Mistral"
        if token.startswith("qwen"):
            return "Alibaba Qwen (DashScope)"
        if token.startswith(("kimi", "moonshot")):
            return "Moonshot (Kimi)"
        if token.startswith("sonar"):
            return "Perplexity"

    if text:
        # The key, the endpoint and the model id are not vendor *words*: an
        # ``openai/gpt-oss-20b`` model on NVIDIA must not read as a request for
        # OpenAI. Strip them before scanning, exactly as the name parser does.
        scrubbed = _URL.sub(" ", text)
        for pattern in _KEY_PATTERNS:
            scrubbed = pattern.sub(" ", scrubbed)
        if cand.model:
            scrubbed = scrubbed.replace(cand.model, " ")
        scrubbed = re.sub(
            r"[A-Za-z0-9][A-Za-z0-9._:\-]*/[A-Za-z0-9][A-Za-z0-9._:\-]*", " ", scrubbed
        )
        lowered = scrubbed.lower()
        for alias in sorted(_PAID_VENDORS, key=len, reverse=True):
            if re.search(
                rf"(?<![A-Za-z0-9_\-]){re.escape(alias)}(?![A-Za-z0-9_\-])", lowered
            ):
                return _PAID_VENDORS[alias]
    return ""


def _refuse_paid(vendor: str) -> str:
    """The only reply a paid vendor gets: refused, with free alternatives."""
    return (
        f"{vendor} charges per token (or requires a card or top-up), so Alan "
        "will not wire it -- this install is free-models only.\n"
        "Nothing was saved. Free backends that are already supported:\n"
        "  - NVIDIA NIM   nvapi-... key  https://integrate.api.nvidia.com/v1\n"
        "  - Groq         gsk_... key    https://api.groq.com/openai/v1\n"
        "  - OpenRouter   sk-or-v1-...   https://openrouter.ai/api/v1 "
        "(model ids ending in :free only)\n"
        "  - Ollama       no key needed  http://localhost:11434/v1\n"
        "Send a key for one of those and I'll wire it."
    )


def _refuse_openrouter_model(model: str) -> str:
    """OpenRouter bills per token unless the model id ends in ``:free``."""
    return (
        f"OpenRouter bills per token unless the model id ends in `:free`, "
        f"and `{model}` does not.\n"
        "Nothing was saved. Re-send it with a free id, for example "
        "`nvidia/nemotron-3-ultra-550b-a55b:free` or "
        "`nvidia/nemotron-3.5-lightning:free`."
    )


# -- acting ---------------------------------------------------------------


def _finish(alan, cand: Candidate) -> str:
    """Complete, verify, save and load the candidate. Always returns a reply."""
    paid = _paid_vendor(cand)
    if paid:
        _PENDING.clear()
        return _refuse_paid(paid)

    label = cand.label or cand.provider or "the provider"

    # A key for a search/reader API is not a model provider. It is saved to
    # config/.env and wired into the tool that uses it -- asking for an
    # "OpenAI-compatible base URL" here is exactly the wrong question.
    service = SERVICES.get(cand.provider or "")
    if service:
        return _finish_service(alan, cand, service)

    if not cand.base_url:
        if not cand.provider:
            return (
                "I could not identify the provider from that key, and I need its "
                "OpenAI-compatible base URL. For example: "
                "https://integrate.api.nvidia.com/v1\n"
                "Or name the service -- a web-search or tool key (Tavily, Jina) "
                "is set up differently from a chat model."
            )
        _remember(cand)
        return (
            f"I have the {label} key, but I don't know its base URL. "
            "Send it (for example https://api.example.com/v1) and I'll finish.\n"
            "If it is a search or tool API rather than a chat model, say which "
            "service it is (for example \"this is a Tavily API key\")."
        )

    if not cand.model:
        guessed = _guess_model(cand.base_url, cand.api_key)
        if guessed:
            cand.model = guessed
        else:
            _remember(cand)
            return (
                f"Got the {label} endpoint, but which model should Alan use?\n"
                "Reply with just the model id (for example "
                "nvidia/nemotron-3-ultra-550b-a55b:free)."
            )

    # The ":free" suffix, not the key, is what pins an OpenRouter request to its
    # no-charge pool. Dropping it turns the route into a per-token bill, and
    # OpenRouter actively suggests the paid slug when a free one is retired.
    if (
        (cand.provider or "").lower().startswith("openrouter")
        and not cand.model.lower().endswith(":free")
    ):
        _PENDING.clear()
        return _refuse_openrouter_model(cand.model)

    if not cand.api_key:
        if re.search(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0)", cand.base_url):
            # A local endpoint ignores the key, but the SDK insists on one.
            cand.api_key = "local"
        else:
            _remember(cand)
            return (
                f"I have the {label} endpoint ({cand.base_url}) and model "
                f"{cand.model}, but not the API key. Paste it and I'll save it."
            )

    ok, note, network = _verify(cand.base_url, cand.api_key, cand.model)
    if not ok and not network:
        return (
            f"I parsed {label} (model {cand.model}) but the check failed: {note}.\n"
            "Nothing was saved -- send it again once that is sorted."
        )

    saved = _save(cand)
    if not saved.get("ok"):
        return f"I could not save that provider: {saved.get('message', 'unknown error')}."

    reload_note = reload_router(alan)
    status = "verified: " + note if ok else "saved unverified: " + note
    tail = (
        f"\nIt is live now -- {reload_note}"
        if reload_note
        else "\nSaved, but no backend came up; check the base URL."
    )
    return (
        f"Added {label} as `{cand.provider}` -- model {cand.model}, "
        f"base {cand.base_url}, key {_mask(cand.api_key)}, "
        f"priority {cand.priority} (lower answers first).\n"
        f"{status}.{tail}\n"
        f'Say "remove provider {cand.provider}" to undo.'
    )


def _finish_service(alan, cand: Candidate, service: dict[str, str]) -> str:
    """Save a non-chat key where it belongs and make it live."""
    label = service.get("label") or cand.label
    use = service.get("use", "its tool")
    env_name = service.get("env", "")

    if cand.provider not in _WIRED_SERVICES:
        return (
            f"{label} is a {service.get('kind', 'service')} API, and Alan has no "
            f"backend wired for it yet -- so I did not save the key. It would "
            f"only sit in a file doing nothing."
        )

    ok, note = _verify_service(cand.provider, cand.api_key)
    if not ok:
        return (
            f"I read the {label} key but the check failed: {note}.\n"
            "Nothing was saved -- paste a fresh key and I'll retry."
        )

    saved = _save_env(env_name, cand.api_key)
    if not saved.get("ok"):
        return f"I could not write {env_name}: {saved.get('message', 'unknown error')}."

    live = reload_internet(alan)
    tail = (
        f"\nIt is live now -- {live}."
        if live
        else "\nSaved; restart Alan if search still looks unchanged."
    )
    return (
        f"Added {label} -- that is a {service.get('kind', 'service')} API, not a "
        f"chat model, so it powers `{use}` instead of answering prompts.\n"
        f"Verified with a real search: {note}.\n"
        f"Key stored locally as `{env_name}` ({_mask(cand.api_key)}); it never "
        f"enters chat history or the model's context.{tail}"
    )


def _verify_service(provider: str, api_key: str) -> tuple[bool, str]:
    """Prove the key works by using it for its real job, not a chat call."""
    if provider == "tavily":
        try:
            from .tools.internet import TavilySearch

            results = TavilySearch(api_key=api_key).search("Alan AI assistant", count=1)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            lowered = text.lower()
            if "401" in text or "403" in text or "invalid" in lowered or "unauthor" in lowered:
                return False, "Tavily rejected the key (401/403)"
            if "could not reach" in lowered:
                return False, "Tavily could not be reached from here"
            return False, f"{type(exc).__name__}: {text[:160]}"
        if not results:
            return False, "Tavily answered but returned no results"
        return True, f"a test search returned {len(results)} result from {results[0]['url'][:60]}"
    return False, f"no verifier for {provider}"


def _save_env(name: str, value: str) -> dict:
    """Write one key to ``config/.env`` and the current process environment."""
    import os

    if not name or not value:
        return {"ok": False, "message": "missing name or value"}
    try:
        from .config import CONFIG_DIR, ENV_FILE

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            from dotenv import set_key

            set_key(str(ENV_FILE), name, value, quote_mode="always")
        except Exception:  # noqa: BLE001 - dotenv is optional at runtime
            with open(ENV_FILE, "a", encoding="utf-8") as handle:
                handle.write(f"{name}={value}\n")
        os.environ[name] = value
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
    return {"ok": True}


def reload_internet(alan) -> str:
    """Rebuild the web backends inside the running assistant.

    The :class:`~alan.tools.internet.Internet` object is mutated in place, so
    every tool that already holds it (``web.search``, ``web.open``) picks up
    the new backend without re-registering anything.
    """
    runtime = getattr(alan, "runtime", None)
    if runtime is None:
        return ""
    from .runtime import build_internet

    internet, note = build_internet(runtime.settings)
    if internet is None:
        return "internet tools are disabled in settings.toml"

    existing = getattr(runtime, "internet", None)
    if existing is not None:
        existing.search_backend = internet.search_backend
        existing.read_backend = internet.read_backend
        existing.last_search = ""
        runtime.internet_note = note
        return note

    # Internet was off at startup: hand the new backend to the tool objects
    # that were built without one, so enabling search does not need a restart.
    runtime.internet = internet
    runtime.internet_note = note
    registry = getattr(runtime, "registry", None)
    for spec in getattr(registry, "_specs", {}).values():
        owner = getattr(getattr(spec, "executor", None), "__self__", None)
        if owner is not None and hasattr(owner, "internet"):
            owner.internet = internet
    return note


def _save(cand: Candidate) -> dict:
    name = _slug(cand.provider) or "custom"
    items = [x for x in load_custom_providers() if x.get("name") != name]
    saved: dict[str, Any] = {
        "name": name,
        "label": cand.label or name,
        "base_url": cand.base_url,
        "api_key": cand.api_key,
        "model": cand.model,
        "priority": cand.priority,
    }
    categories = normalize_categories(cand.categories)
    if categories:
        saved["categories"] = list(categories)
    model_capabilities = normalize_model_capabilities(cand.model_capabilities)
    if model_capabilities:
        saved["model_capabilities"] = {
            model: list(capabilities)
            for model, capabilities in model_capabilities.items()
        }
    items.append(saved)
    try:
        save_custom_providers(items)
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}


def _remove(alan, text: str) -> str:
    items = load_custom_providers()
    saved = [str(x.get("name") or "") for x in items if x.get("name")]

    name = ""
    # The exact saved name is the safest match: it survives any phrasing.
    for candidate in sorted(saved, key=len, reverse=True):
        if re.search(rf"\b{re.escape(candidate)}\b", text, re.I):
            name = candidate
            break
    if not name:
        match = re.search(
            r"\bprovider\b\s*(?:[:=]|\bis\b|called|named)?\s*[`\"']?([A-Za-z0-9._\-]+)",
            text,
            re.I,
        )
        if match:
            token = match.group(1).lower()
            if token not in {"the", "a", "an", "is", "named", "called", "and"}:
                name = _slug(token)
    if not name:
        name = _named_provider(text)

    if not name:
        return f"Which provider? Saved ones: {', '.join(saved) or 'none'}."

    kept = [x for x in items if x.get("name") != name]
    if len(kept) == len(items):
        return f"No saved provider called `{name}`. Saved ones: {', '.join(saved) or 'none'}."
    save_custom_providers(kept)
    reload_router(alan)
    return f"Removed `{name}`. Alan will stop routing to it immediately."


def _describe(alan) -> str:
    lines = ["Saved API providers:"]
    customs = load_custom_providers()
    if customs:
        for item in customs:
            lines.append(
                f"  {item.get('name')} -- {item.get('label', '')} "
                f"({item.get('model', '?')}) key {_mask(item.get('api_key', ''))}"
            )
    else:
        lines.append("  none added by chat yet")

    lines.append("")
    lines.append("Live backends right now:")
    try:
        models = alan.runtime.status().get("models", [])
    except Exception:
        models = []
    if models:
        for entry in models:
            lines.append(
                f"  {entry.get('provider')}:{entry.get('model')}"
                f"{'' if entry.get('available', True) else ' (unavailable)'}"
            )
    else:
        lines.append("  none reported")

    try:
        internet_note = getattr(alan.runtime, "internet_note", "")
    except Exception:
        internet_note = ""
    if internet_note:
        lines.append(f"  web search: {internet_note}")
    return "\n".join(lines)


def _remember(cand: Candidate) -> None:
    _PENDING["candidate"] = cand
    _PENDING["at"] = time.time()


def _mask(key: str) -> str:
    if not key:
        return "(none)"
    if len(key) <= 8:
        return "****"
    return f"{key[:3]}...{key[-4:]}"


# -- verification ---------------------------------------------------------


def _verify(base_url: str, api_key: str, model: str) -> tuple[bool, str, bool]:
    """Return ``(ok, note, network_only)``.

    ``network_only`` marks the case where the endpoint could not be reached at
    all: the configuration may still be right, so it is saved with a warning
    rather than refused.

    A busy endpoint is tried again before it is believed: a 550B model behind a
    shared queue answers 503 "temporarily overloaded" often enough that a
    single probe would reject perfectly good keys.
    """
    last: tuple[bool, str, bool] = (False, "not attempted", False)
    for attempt in range(3):
        ok, note, network = _probe_completion(base_url, api_key, model)
        if ok or not network:
            return ok, note, network
        last = (ok, note, network)
        if attempt < 2:
            time.sleep(2.0 * (attempt + 1))
    return last


def _probe_completion(
    base_url: str, api_key: str, model: str
) -> tuple[bool, str, bool]:
    try:
        from openai import OpenAI

        client = OpenAI(api_key=api_key, base_url=base_url, timeout=60.0)
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
            max_tokens=32,
        )
        text = (resp.choices[0].message.content or "").strip()
        return True, f"the model answered {text[:60]!r}" if text else "the endpoint answered", False
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        text = str(exc)
        lowered = text.lower()
        status = getattr(exc, "status_code", None)
        if status in (503, 529) or "temporarily overloaded" in lowered or "service unavailable" in lowered:
            return False, "the endpoint is temporarily overloaded (503)", True
        if status == 429 or name == "RateLimitError":
            return True, "the key was accepted (rate-limited right now)", False
        if status == 402 or "no remaining credits" in lowered:
            if "huggingface" in base_url.lower():
                return (
                    False,
                    "the key is valid but that account has no Inference Providers "
                    "credits left (402) -- top up at huggingface.co/settings/billing",
                    False,
                )
            if "openrouter" in base_url.lower():
                return (
                    False,
                    "the key is valid but that account has never purchased credits "
                    "(402) -- add credits at openrouter.ai/settings/credits",
                    False,
                )
            if "deepseek" in base_url.lower():
                return (
                    False,
                    "the key is valid but that account has no balance left "
                    "(402) -- top up at platform.deepseek.com/top_up",
                    False,
                )
            if "minimax" in base_url.lower():
                return (
                    False,
                    "the key is valid but that MiniMax account's balance is empty "
                    "(402) -- top up in the platform console",
                    False,
                )
            return False, "the key is valid but that account has no credits left (402)", False
        # xAI answers a brand-new team with 403 "your team doesn't have any
        # credits or licenses yet". That is an entitlement problem, not a bad
        # key, and telling the user their key was rejected would have them
        # regenerate a perfectly good one.
        if status == 403 or "permission-denied" in lowered:
            if any(word in lowered for word in ("credit", "license", "quota", "billing")):
                return (
                    False,
                    "the key is valid but that team has no credits or licenses yet "
                    "(403) -- buy credits in the vendor's console",
                    False,
                )
            return False, "the API key was rejected (403 forbidden)", False
        if name in {"AuthenticationError", "PermissionDeniedError"}:
            return False, "the API key was rejected (401/403)", False
        if name == "NotFoundError":
            if any(w in lowered for w in ("no longer available", "retired", "end of life")):
                return False, f"model {model!r} has been retired by the vendor (404)", False
            return False, f"model {model!r} was not found at that endpoint", False
        if name == "BadRequestError":
            return False, f"the endpoint refused the request: {text[:160]}", False
        if name in {"APIConnectionError", "APITimeoutError", "ConnectError"}:
            return False, "the endpoint could not be reached from here", True
        if "410" in text or "end of life" in text.lower():
            return False, f"model {model!r} is gone from that endpoint (410)", False
        return False, f"{name}: {text[:160]}", False


def _guess_model(base_url: str, api_key: str) -> str:
    """Ask the endpoint for its model list and pick one when it is unambiguous."""
    url = base_url.rstrip("/") + "/models"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "alan-desktop",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return ""

    entries = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return ""

    blocked = ("embed", "whisper", "tts", "dall", "image", "guard", "rerank", "moderation")
    names = []
    for entry in entries:
        if isinstance(entry, dict):
            name = str(entry.get("id") or entry.get("name") or "")
        else:
            name = str(entry)
        if not name or any(word in name.lower() for word in blocked):
            continue
        names.append(name)

    if not names or len(names) > 25:
        return ""
    # Prefer the models that advertise themselves as chat/instruct, then the
    # shortest id (vendors put their flagship at the top of the namespace).
    names.sort(key=lambda n: (0 if re.search(r"chat|instruct|large", n, re.I) else 1, len(n)))
    return names[0]


# -- live reload ----------------------------------------------------------


def reload_router(alan) -> str:
    """Rebuild the model router inside the running assistant.

    Returns the new backend description, or ``""`` when nothing came up. The
    conversation, memory and tools are untouched. The router, AMI registries,
    orchestrator routing reference and vision tool router are rebuilt together
    from the same saved configuration so no stale decision can outlive the
    change.
    """
    if alan is None:
        return ""
    runtime = getattr(alan, "runtime", None)
    if runtime is None:
        return ""

    from .runtime import _attach_ami_components, _build_ami_components, build_router

    try:
        router, note = build_router(runtime.settings)
        ami_components = _build_ami_components(
            runtime.settings, getattr(runtime, "selection_manager", None)
        )
    except Exception:  # noqa: BLE001
        return ""
    if not getattr(router, "providers", None):
        return ""

    if getattr(router, "bus", None) is None:
        router.bus = runtime.bus
    runtime.router = router
    _attach_ami_components(runtime, ami_components)
    runtime.model_note = note

    return ", ".join(p.describe() for p in router.providers)
