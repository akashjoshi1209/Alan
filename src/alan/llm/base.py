"""Provider abstraction for Alan's language backends."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Iterable, Iterator, Optional, Sequence

Message = dict  # {"role": "user"|"assistant"|"system", "content": str}


class ProviderError(RuntimeError):
    """Raised when a provider cannot fulfil a request."""


class Provider(ABC):
    """A minimal chat-completion backend.

    Carries the two routing signals that only the operator can know: how much
    this backend is preferred (``priority``) and what it is actually good at
    (``categories``). Both default to "no opinion", so a provider constructed
    without them still ranks -- it just never wins on a tie it did not earn.
    """

    name: str = "provider"
    model: str = ""

    def __init__(
        self,
        model: str = "",
        base_url: str = "",
        temperature: float = 0.7,
        max_tokens: int = 1024,
        priority: int = 100,
        categories: object = None,
        connect_timeout: float = 30.0,
        **_: object,
    ) -> None:
        if model:
            self.model = model
        self.base_url = base_url
        self.temperature = temperature
        self.max_tokens = max_tokens
        #: Ceiling on the TCP + TLS handshake. Deliberately wider than the
        #: SDKs' 5.0s default: that number assumes a clean link, and any TLS
        #: inspecting proxy or antivirus web filter pushes the handshake well
        #: past it, which then gets reported as a provider failure. The read
        #: timeout is left at the SDK default so a stuck generation still ends.
        self.connect_timeout = float(connect_timeout or 30.0)
        #: Lower wins (0 = preferred). 100 is deliberately neutral: it is the
        #: value every provider reports when config says nothing, so an unset
        #: priority cannot be mistaken for a strong one.
        self.priority_value = int(priority)
        #: Operator-stated capabilities. Left unset, the adapter infers them
        #: from the model name, which is a guess and is treated as one.
        if categories:
            self.categories = frozenset(categories)

    @abstractmethod
    def chat(
        self,
        messages: Sequence[Message],
        system: str | None = None,
        images: Optional[Sequence[str]] = None,
    ) -> str:
        """Return the assistant's full reply for the given conversation."""

    def priority(self) -> int:
        """Lower wins when several models are eligible (0 = preferred)."""
        return self.priority_value

    def stream(
        self,
        messages: Sequence[Message],
        system: str | None = None,
        images: Optional[Sequence[str]] = None,
    ) -> Iterator[str]:
        """Yield reply text incrementally. Default: fall back to chat()."""
        yield self.chat(messages, system, images=images)

    def available(self) -> tuple[bool, str]:
        """Return (is_available, reason)."""
        return True, "ready"

    def describe(self) -> str:
        return f"{self.name}:{self.model}" if self.model else self.name

    def close(self) -> None:
        """Release any network client held by the provider."""
        return None


def _merge_system(
    messages: Sequence[Message], system: str | None
) -> list[Message]:
    """Return a copy of messages with the system prompt first (if any)."""
    merged: list[Message] = []
    if system:
        merged.append({"role": "system", "content": system})
    merged.extend(dict(m) for m in messages)
    return merged


def as_text(chunks: Iterable[str]) -> str:
    return "".join(chunks)


#: Image media types Alan is willing to send to a provider. An unknown format
#: is rejected rather than forwarded: a provider may silently drop it, and a
#: "vision" result then looks successful while no image was ever interpreted.
_SUPPORTED_IMAGE_MEDIA_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)
#: Upper bound on a direct ``images=`` data URI. The vision engine applies its
#: own tighter configured cap before base64 expansion; this catches oversized
#: payloads that bypass that engine.
_MAX_IMAGE_DATA_URI_CHARS = 12 * 1024 * 1024
_DATA_URI_RE = re.compile(
    r"^data:(image/[A-Za-z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)$"
)


def image_block_url(block: object) -> str | None:
    """Return the data URI carried by an OpenAI-style image block, if any."""
    if not isinstance(block, dict) or block.get("type") != "image_url":
        return None
    value = block.get("image_url")
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        url = value.get("url")
        return url if isinstance(url, str) else None
    return None


def parse_image_data_uri(url: object) -> tuple[str, str]:
    """Validate an image data URI and return ``(media_type, base64_payload)``.

    The payload is returned as text, not decoded, so providers can hand the
    original base64 to their SDK without an extra byte copy. Credentials are
    never included in the error: the payload may itself be screenshot content.
    """
    if not isinstance(url, str):
        raise ProviderError("invalid image payload")
    match = _DATA_URI_RE.fullmatch(url.strip())
    if not match or len(url.strip()) > _MAX_IMAGE_DATA_URI_CHARS:
        raise ProviderError("invalid image payload")
    media_type = match.group(1).lower()
    if media_type not in _SUPPORTED_IMAGE_MEDIA_TYPES:
        raise ProviderError("unsupported image format")
    payload = re.sub(r"\s+", "", match.group(2))
    if not payload:
        raise ProviderError("invalid image payload")
    return media_type, payload


#: Phrases the SDKs and their HTTP layer use for a handshake that never
#: finished. Matched case-insensitively against the whole exception chain,
#: because the signal is one level down: ``openai.APITimeoutError`` only says
#: "Request timed out.", while the ``httpcore`` ConnectTimeout that caused it
#: says which phase actually failed.
_CONNECT_TIMEOUT_MARKERS = (
    "handshake operation timed out",
    "connecttimeout",
    "connect timeout",
    "all connection attempts failed",
)


def _is_connect_timeout(exc: BaseException) -> bool:
    """Did the request fail before it reached the API, during connect?

    Walks ``__cause__``/``__context__`` rather than inspecting ``exc`` alone:
    the SDK wraps the HTTP layer's error, and the wrapper deliberately loses
    the distinction between "never connected" and "connected, then stalled",
    which is the whole difference between a local network problem and a slow
    model. Markers are matched against the type name as well as the text, since
    several of these carry a terse message and a descriptive class.
    """
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        text = f"{type(node).__name__} {node}".lower()
        if any(marker in text for marker in _CONNECT_TIMEOUT_MARKERS):
            return True
        node = node.__cause__ or node.__context__
    return False


def connect_hint(exc: BaseException, connect_timeout: float) -> str:
    """Explain a connect-phase failure, or return ``""`` when it was not one.

    Appended to the provider's own message rather than replacing it, so the
    underlying SDK text -- which is what gets searched for -- stays intact.

    Without this, a connect timeout reads as ``groq stream failed: Request
    timed out.``, which sends the operator to the provider's dashboard to
    investigate a service that was never reached and was answering correctly
    all along. That exact misdirection cost an hour of tracing on this
    machine, where an antivirus web filter was adding ~10.5s to every TLS
    handshake against the SDK's 5.0s default.
    """
    if not _is_connect_timeout(exc):
        return ""
    return (
        f" (the TLS handshake did not finish within {connect_timeout:g}s, so "
        f"the request never reached the provider -- this points at a local "
        f"network filter, proxy or antivirus web-protection module delaying "
        f"HTTPS, not at the API. Raise connect_timeout under [provider] in "
        f"config/settings.toml, or exclude this application from HTTPS "
        f"inspection.)"
    )
