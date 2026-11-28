"""Cloud providers: OpenAI and Anthropic."""

from __future__ import annotations

from typing import Iterator, Optional, Sequence

from .base import (
    Message,
    Provider,
    ProviderError,
    _merge_system,
    connect_hint,
    image_block_url,
    parse_image_data_uri,
)
from ..config import API_KEY_ENV, get_api_key

#: Read/write ceiling passed to the SDKs. Equal to their own default, so
#: widening the connect phase below is the only behavioural change: a hung
#: generation is bounded exactly as it was before.
_READ_TIMEOUT = 60.0


def _openai_content_blocks(content: object) -> object:
    """Translate preserved OpenAI-style image blocks without stringifying them."""
    if not isinstance(content, list):
        return content
    blocks: list[object] = []
    for block in content:
        url = image_block_url(block)
        if url is None:
            blocks.append(dict(block) if isinstance(block, dict) else block)
            continue
        media_type, _payload = parse_image_data_uri(url)
        value = block["image_url"]
        image_url = dict(value) if isinstance(value, dict) else {}
        image_url["url"] = url
        # ``media_type`` is validated above; the SDK receives the original data
        # URI so no image bytes are copied here.
        del media_type
        blocks.append({"type": "image_url", "image_url": image_url})
    return blocks


def _openai_messages(
    messages: Sequence[Message],
    system: str | None,
    images: Optional[Sequence[str]] = None,
) -> list[dict]:
    merged = _merge_system(messages, system)
    prepared = [
        {"role": msg.get("role", "user"), "content": _openai_content_blocks(msg.get("content", ""))}
        for msg in merged
    ]
    if images:
        extra = []
        for url in images:
            parse_image_data_uri(url)
            extra.append({"type": "image_url", "image_url": {"url": url}})
        for msg in reversed(prepared):
            if msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                elif not isinstance(content, list):
                    content = []
                msg["content"] = list(content) + extra
                break
    return prepared


def _anthropic_content_blocks(content: object) -> object:
    """Translate OpenAI-style image blocks into Anthropic's native shape."""
    if not isinstance(content, list):
        return content
    blocks: list[object] = []
    for block in content:
        url = image_block_url(block)
        if url is None:
            blocks.append(dict(block) if isinstance(block, dict) else block)
            continue
        media_type, payload = parse_image_data_uri(url)
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": payload,
                },
            }
        )
    return blocks


def _anthropic_split(
    messages: Sequence[Message],
    system: str | None,
    images: Optional[Sequence[str]] = None,
) -> tuple[str, list]:
    """Split system text and translate structured image content for Anthropic."""
    system_parts = [system] if system else []
    convo: list[dict] = []
    for msg in messages:
        if msg.get("role") == "system":
            content = msg.get("content", "")
            if isinstance(content, list):
                system_parts.extend(
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            else:
                system_parts.append(str(content))
            continue
        convo.append(
            {
                "role": msg.get("role", "user"),
                "content": _anthropic_content_blocks(msg.get("content", "")),
            }
        )
    if images:
        extra = []
        for url in images:
            media_type, payload = parse_image_data_uri(url)
            extra.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": payload,
                    },
                }
            )
        for msg in reversed(convo):
            if msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                elif not isinstance(content, list):
                    content = []
                msg["content"] = list(content) + extra
                break
    return "\n\n".join(p for p in system_parts if p), convo


class OpenAIProvider(Provider):
    """Any backend that speaks the OpenAI wire format.

    OpenAI itself, Groq, OpenRouter, DeepSeek, xAI, Mistral and Google's
    OpenAI-compatible endpoint all work through this one class: they differ only
    in which env var holds the key and what the base URL is, which is precisely
    what ``provider`` (for the key, via ``API_KEY_ENV``) and ``base_url`` are
    for. Anthropic, which does not speak that format, has its own class below.

    Giving it the *provider name* rather than the key's env var name keeps
    ``config.API_KEY_ENV`` as the single map: a new provider then only has to
    appear there, and both key lookup and redaction follow automatically.
    """

    name = "openai"

    def __init__(
        self,
        model: str = "gpt-4o-mini",
        base_url: str = "",
        provider: str = "openai",
        api_key: str | None = None,
        **kwargs,
    ):
        super().__init__(model=model, base_url=base_url, **kwargs)
        self.name = provider
        self._api_key = api_key if api_key else get_api_key(provider)
        self._client = None

    def _get_client(self):
        if self._client is None:
            from openai import OpenAI
            from openai import Timeout as OpenAITimeout

            params: dict = {
                "api_key": self._api_key,
                # Only the connect phase is widened. The SDK defaults it to
                # 5.0s, which assumes a clean link and cannot survive a TLS
                # inspecting proxy or an antivirus web filter -- both of which
                # push the handshake well past that and then get reported as a
                # provider timeout. Read/write stay at the SDK's default.
                "timeout": OpenAITimeout(
                    _READ_TIMEOUT, connect=self.connect_timeout
                ),
            }
            if self.base_url:
                params["base_url"] = self.base_url
            self._client = OpenAI(**params)
        return self._client

    def available(self) -> tuple[bool, str]:
        if not self._api_key:
            env = API_KEY_ENV.get(self.name, f"{self.name.upper()}_API_KEY")
            return False, f"{env} is not set (see config/.env)"
        return True, "ready"

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    def chat(
        self,
        messages: Sequence[Message],
        system: str | None = None,
        images: Optional[Sequence[str]] = None,
    ) -> str:
        try:
            client = self._get_client()
            merged = _openai_messages(messages, system, images)
            resp = client.chat.completions.create(
                model=self.model,
                messages=merged,  # type: ignore[arg-type]
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                f"{self.name} request failed: {exc}"
                f"{connect_hint(exc, self.connect_timeout)}"
            ) from exc
        return resp.choices[0].message.content or (
            "I'm having trouble generating a response right now. "
            "Please try again in a moment."
        )

    def stream(
        self,
        messages: Sequence[Message],
        system: str | None = None,
        images: Optional[Sequence[str]] = None,
    ) -> Iterator[str]:
        try:
            client = self._get_client()
            merged = _openai_messages(messages, system, images)
            events = client.chat.completions.create(
                model=self.model,
                messages=merged,  # type: ignore[arg-type]
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                stream=True,
            )
            for event in events:
                delta = event.choices[0].delta.content
                if delta:
                    yield delta
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                f"{self.name} stream failed: {exc}"
                f"{connect_hint(exc, self.connect_timeout)}"
            ) from exc


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(
        self, model: str = "claude-3-5-sonnet-latest", base_url: str = "", **kwargs
    ):
        super().__init__(model=model, base_url=base_url, **kwargs)
        self._api_key = get_api_key("anthropic")
        self._client = None

    def _get_client(self):
        if self._client is None:
            from anthropic import Anthropic
            from anthropic import Timeout as AnthropicTimeout

            params: dict = {
                "api_key": self._api_key,
                # Same reasoning as OpenAIProvider: widen only the connect
                # phase, which is where a local HTTPS filter shows up.
                "timeout": AnthropicTimeout(
                    _READ_TIMEOUT, connect=self.connect_timeout
                ),
            }
            if self.base_url:
                params["base_url"] = self.base_url
            self._client = Anthropic(**params)
        return self._client

    def available(self) -> tuple[bool, str]:
        if not self._api_key:
            return False, "ANTHROPIC_API_KEY is not set (see config/.env)"
        return True, "ready"

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    @staticmethod
    def _split(
        messages: Sequence[Message],
        system: str | None,
        images: Optional[Sequence[str]] = None,
    ) -> tuple[str, list]:
        return _anthropic_split(messages, system, images)

    def chat(
        self,
        messages: Sequence[Message],
        system: str | None = None,
        images: Optional[Sequence[str]] = None,
    ) -> str:
        client = self._get_client()
        sys_text, convo = self._split(messages, system, images)
        try:
            resp = client.messages.create(
                model=self.model,
                system=sys_text or None,  # type: ignore[arg-type]
                messages=convo,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                f"Anthropic request failed: {exc}"
                f"{connect_hint(exc, self.connect_timeout)}"
            ) from exc
        return "".join(
            block.text for block in resp.content if getattr(block, "type", "") == "text"
        )

    def stream(
        self,
        messages: Sequence[Message],
        system: str | None = None,
        images: Optional[Sequence[str]] = None,
    ) -> Iterator[str]:
        client = self._get_client()
        sys_text, convo = self._split(messages, system, images)
        try:
            with client.messages.stream(
                model=self.model,
                system=sys_text or None,  # type: ignore[arg-type]
                messages=convo,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            ) as events:
                for text in events.text_stream:
                    yield text
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(
                f"Anthropic stream failed: {exc}"
                f"{connect_hint(exc, self.connect_timeout)}"
            ) from exc
