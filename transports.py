"""Model transports: Anthropic (official SDK), OpenAI-compatible HTTP, simulated.

A transport turns one :class:`Request` into one :class:`Reply`. It never
retries; :mod:`swarm` owns retry, backoff and concurrency.
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from codec import estimate_tokens


@dataclass(frozen=True)
class Request:
    """One single-turn, tool-free inference call."""

    model: str
    static: str        # byte-stable prefix shared by every worker (cacheable)
    user: str          # the per-call payload
    max_tokens: int
    stop: tuple[str, ...] = ()
    prefill: str = ""
    profile: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Reply:
    """A model reply with the provider's own token accounting."""

    text: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    truncated: bool = False
    refused: bool = False


class TransportError(Exception):
    """A failed call. ``status`` is the HTTP status, or ``None`` for network errors."""

    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status in (408, 409, 429) or self.status >= 500


class Transport(Protocol):
    async def complete(self, request: Request) -> Reply: ...


def _retry_after(headers: Any) -> float | None:
    try:
        return float(headers.get("retry-after"))
    except (TypeError, ValueError, AttributeError):
        return None


# --------------------------------------------------------------------------- #
# Anthropic Messages API through the official SDK
# --------------------------------------------------------------------------- #


class AnthropicTransport:
    """Native Anthropic path. Needs ``pip install anthropic`` and credentials."""

    def __init__(self, client: Any = None):
        try:
            import anthropic
        except ImportError as exc:
            raise RuntimeError(
                "the Anthropic provider needs the SDK: pip install anthropic "
                "(or use provider: openai_compatible)"
            ) from exc
        self._sdk = anthropic
        # Retries are owned by the swarm so they share one backoff policy.
        self._client = client or anthropic.AsyncAnthropic(max_retries=0)

    @staticmethod
    def build_kwargs(request: Request) -> dict[str, Any]:
        """Translate a :class:`Request` into ``messages.create`` arguments."""
        profile = request.profile
        messages: list[dict[str, Any]] = [{"role": "user", "content": request.user}]
        if request.prefill and profile.get("prefill"):
            messages.append({"role": "assistant", "content": request.prefill})
        kwargs: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": [{
                "type": "text",
                "text": request.static,
                "cache_control": {"type": "ephemeral"},
            }],
            "messages": messages,
        }
        if request.stop:
            kwargs["stop_sequences"] = list(request.stop)
        if profile.get("thinking"):
            kwargs["thinking"] = {"type": profile["thinking"]}
            if profile.get("thinking_budget"):       # models that take a fixed thinking budget
                kwargs["thinking"]["budget_tokens"] = profile["thinking_budget"]
        if profile.get("effort"):
            kwargs["output_config"] = {"effort": profile["effort"]}
        return kwargs

    async def complete(self, request: Request) -> Reply:
        sdk = self._sdk
        try:
            message = await self._client.messages.create(**self.build_kwargs(request))
        except sdk.RateLimitError as exc:
            raise TransportError(str(exc), 429, _retry_after(exc.response.headers)) from exc
        except sdk.APIStatusError as exc:
            raise TransportError(str(exc), exc.status_code, _retry_after(exc.response.headers)) from exc
        except sdk.APIConnectionError as exc:
            raise TransportError(f"connection error: {exc}") from exc
        text = "".join(block.text for block in message.content if block.type == "text")
        usage = message.usage
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        return Reply(
            text=text,
            # usage.input_tokens counts only the uncached part of the prompt
            input_tokens=usage.input_tokens + cache_read + cache_write,
            output_tokens=usage.output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            truncated=message.stop_reason == "max_tokens",
            refused=message.stop_reason == "refusal",
        )


# --------------------------------------------------------------------------- #
# OpenAI-compatible chat completions (Groq, OpenRouter, vLLM, SGLang, ...)
# --------------------------------------------------------------------------- #

HttpPost = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]]


def _urllib_post(url: str, headers: dict[str, str], body: bytes, timeout: float):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class OpenAICompatTransport:
    """``POST {base_url}/chat/completions`` using only the standard library.

    The API key is read from the environment variable named by
    ``api_key_env``; it is never logged. Proxy settings come from the usual
    ``HTTPS_PROXY`` variables.
    """

    def __init__(self, base_url: str, api_key_env: str = "OPENAI_API_KEY",
                 timeout: float = 120.0, post: HttpPost = _urllib_post):
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._key_env = api_key_env
        self._timeout = timeout
        self._post = post

    @staticmethod
    def build_body(request: Request) -> dict[str, Any]:
        """Translate a :class:`Request` into a chat-completions body."""
        profile = request.profile
        system: Any = request.static
        if profile.get("cache_control"):   # OpenRouter passes this through to Anthropic
            system = [{"type": "text", "text": request.static,
                       "cache_control": {"type": "ephemeral"}}]
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": request.user},
        ]
        if request.prefill and profile.get("prefill"):
            messages.append({"role": "assistant", "content": request.prefill})
        body: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            profile.get("max_tokens_param", "max_tokens"): request.max_tokens,
        }
        if request.stop:
            body["stop"] = list(request.stop)
        body.update(profile.get("extra_body") or {})
        return body

    async def complete(self, request: Request) -> Reply:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {os.environ.get(self._key_env, '')}",
            "User-Agent": "claude-token-floor",
        }
        payload = json.dumps(self.build_body(request)).encode("utf-8")
        try:
            status, response_headers, raw = await asyncio.to_thread(
                self._post, self._url, headers, payload, self._timeout
            )
        except (OSError, urllib.error.URLError) as exc:
            raise TransportError(f"connection error: {exc}") from exc
        if status != 200:
            lowered = {k.lower(): v for k, v in response_headers.items()}
            detail = raw[:300].decode("utf-8", "replace")
            raise TransportError(f"HTTP {status}: {detail}", status, _retry_after(lowered))
        try:
            data = json.loads(raw)
            choice = data["choices"][0]
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise TransportError(f"malformed response: {raw[:200]!r}", 502) from exc
        text = choice.get("message", {}).get("content") or ""
        details = usage.get("prompt_tokens_details") or {}
        return Reply(
            text=text,
            input_tokens=usage.get("prompt_tokens", estimate_tokens(request.static + request.user)),
            output_tokens=usage.get("completion_tokens", estimate_tokens(text)),
            cache_read_tokens=details.get("cached_tokens", 0) or 0,
            cache_write_tokens=details.get("cache_write_tokens", 0) or 0,
            truncated=choice.get("finish_reason") == "length",
            refused=choice.get("finish_reason") == "content_filter",
        )


# --------------------------------------------------------------------------- #
# Simulated transport for the offline demo
# --------------------------------------------------------------------------- #


class SimulatedTransport:
    """Offline stand-in for a model.

    ``answer`` receives the :class:`Request` and returns the reply text.
    Token counts are estimates from :func:`codec.estimate_tokens`, counted the
    way a provider would bill them: static prefix + user payload + prefill as
    input, reply text as output. No caching discount is simulated.
    """

    def __init__(self, answer: Callable[[Request], str]):
        self._answer = answer
        self.calls = 0

    async def complete(self, request: Request) -> Reply:
        self.calls += 1
        text = self._answer(request)
        prefill = request.prefill if request.profile.get("prefill") else ""
        return Reply(
            text=text,
            input_tokens=estimate_tokens(request.static) + estimate_tokens(request.user)
            + estimate_tokens(prefill),
            output_tokens=max(1, estimate_tokens(text)),
        )
