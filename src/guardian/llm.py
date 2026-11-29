"""Model clients.

OpenAICompatClient talks to any OpenAI-compatible chat completions endpoint (Gemini, Groq,
OpenRouter, GitHub Models, Ollama, OpenAI). ScriptedClient replays a JSON script so the whole
pipeline can be tested offline and deterministically. RecordingClient wraps a live client and
saves its answers in that script format.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from .config import LLMSettings
from .roles import needs_key

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Any  # dict when the model sent valid JSON; the raw string otherwise


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    # Set when the provider refused the model's reply because its tool call was malformed (an unknown
    # tool, or arguments that do not match the schema). The reply never reached Guardian; the
    # orchestrator tells the model what was wrong and lets it try again.
    rejected: str | None = None

    def as_message(self) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": tc.arguments if isinstance(tc.arguments, str) else json.dumps(tc.arguments),
                    },
                }
                for tc in self.tool_calls
            ]
        return message

    def to_script(self) -> dict[str, Any]:
        item = {
            "content": self.content,
            "tool_calls": [{"name": tc.name, "arguments": tc.arguments} for tc in self.tool_calls],
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }
        if self.rejected:
            item["rejected"] = self.rejected
        return item


class LLMClient(Protocol):
    model: str

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse: ...


def _parse_arguments(raw: Any) -> Any:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return raw
    return value if isinstance(value, dict) else raw


def _provider_message(response: httpx.Response) -> str:
    """The provider's own explanation of an error, such as which rate limit was hit, as ': <text>'.

    Without it a run that ends on repeated 429s says only "HTTP 429", and the user cannot tell a
    short per-minute limit from an exhausted daily quota or an overloaded model.
    """
    try:
        body = response.json()
    except (json.JSONDecodeError, ValueError):
        text = response.text.strip()
        return f": {text[:200]}" if text else ""
    if isinstance(body, list) and body:
        body = body[0]
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else (error if isinstance(error, str) else None)
    return f": {' '.join(str(message).split())[:300]}" if message else ""


def tool_call_rejection(response: httpx.Response) -> str | None:
    """The provider's reason when it refused a reply for a malformed tool call, else None.

    Groq and other OpenAI-compatible servers validate tool calls server-side and answer HTTP 400 with
    code "tool_use_failed" when the model names a tool that does not exist or sends arguments that
    do not match the schema. That is a mistake the model can correct, not a broken request.
    """
    if response.status_code != 400:
        return None
    try:
        error = response.json().get("error") or {}
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(error, dict) or error.get("code") != "tool_use_failed":
        return None
    message = str(error.get("message") or "the tool call was invalid")
    return message.replace("Tool call validation failed: tool call validation failed: ", "")[:400]


def parse_completion(body: dict[str, Any]) -> LLMResponse:
    try:
        message = body["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"unexpected response shape: {str(body)[:300]}") from exc
    calls = []
    for raw in message.get("tool_calls") or []:
        fn = raw.get("function") or {}
        calls.append(
            ToolCall(
                id=raw.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                name=fn.get("name", ""),
                arguments=_parse_arguments(fn.get("arguments")),
            )
        )
    usage = body.get("usage") or {}
    return LLMResponse(
        content=message.get("content"),
        tool_calls=calls,
        input_tokens=int(usage.get("prompt_tokens") or 0),
        output_tokens=int(usage.get("completion_tokens") or 0),
    )


class OpenAICompatClient:
    def __init__(
        self,
        settings: LLMSettings,
        transport: httpx.BaseTransport | None = None,
        backoff_base_s: float = 1.0,
        sleep=time.sleep,
        stream: str = "auto",
    ):
        if needs_key(settings):
            raise LLMError("GUARDIAN_LLM_API_KEY is not set (use --script for offline mode)")
        self.model = settings.model
        self._settings = settings
        self._backoff = backoff_base_s
        self._sleep = sleep
        # auto: stream while a live view is watching, and stop trying after the server refuses once.
        # on: same, but a refusal is reported in the trace. off: never stream.
        self.stream = stream
        self._stream_ok = stream != "off"
        headers = {"Content-Type": "application/json"}
        if settings.api_key:
            headers["Authorization"] = f"Bearer {settings.api_key}"
        self._http = httpx.Client(
            base_url=settings.base_url.rstrip("/") + "/", headers=headers, timeout=settings.timeout_s, transport=transport
        )

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        from . import live

        if self._stream_ok and live.current() is not None:
            try:
                return self._complete(messages, tools, stream=True)
            except _StreamUnsupported as exc:
                self._stream_ok = False  # this server does not stream; ask it the plain way from now on
                live.delta(f"[streaming is not available on this endpoint: {exc}; showing whole replies]\n")
        return self._complete(messages, tools, stream=False)

    def _complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], stream: bool) -> LLMResponse:
        payload = {"model": self.model, "messages": messages, "tools": tools, "tool_choice": "auto", "temperature": 0}
        if _is_anthropic(self._settings.base_url):
            del payload["temperature"]
        if self._settings.max_output_tokens:
            payload["max_tokens"] = self._settings.max_output_tokens
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        last_error = "no attempt made"
        retry_after: str | None = None
        for attempt in range(self._settings.max_retries + 1):
            if attempt:
                self._sleep(self._delay(attempt, retry_after))
            retry_after = None
            if stream:
                try:
                    with self._http.stream("POST", "chat/completions", json=payload) as response:
                        if response.status_code in RETRYABLE_STATUS:
                            response.read()
                            last_error = f"HTTP {response.status_code}" + _provider_message(response)
                            retry_after = response.headers.get("retry-after")
                            continue
                        if response.status_code >= 400:
                            response.read()
                            rejection = tool_call_rejection(response)
                            if rejection:
                                return LLMResponse(content=None, rejected=rejection)
                            raise _StreamUnsupported(f"HTTP {response.status_code}")
                        if "text/event-stream" not in response.headers.get("content-type", ""):
                            response.read()
                            try:
                                return parse_completion(response.json())  # the server ignored stream: fine
                            except (json.JSONDecodeError, ValueError) as exc:
                                raise _StreamUnsupported("reply was neither a stream nor JSON") from exc
                        return parse_completion(read_stream(response.iter_lines()))
                except _StreamRejected as exc:
                    return LLMResponse(content=None, rejected=str(exc))
                except httpx.TimeoutException:
                    last_error = "request timed out"
                    continue
                except httpx.TransportError as exc:
                    last_error = f"network error: {exc.__class__.__name__}"
                    continue
            try:
                response = self._http.post("chat/completions", json=payload)
            except httpx.TimeoutException:
                last_error = "request timed out"
                continue
            except httpx.TransportError as exc:
                last_error = f"network error: {exc.__class__.__name__}"
                continue
            if response.status_code in RETRYABLE_STATUS:
                last_error = f"HTTP {response.status_code}" + _provider_message(response)
                retry_after = response.headers.get("retry-after")
                continue
            rejection = tool_call_rejection(response)
            if rejection:
                return LLMResponse(content=None, rejected=rejection)
            if response.status_code >= 400:
                raise LLMError(f"HTTP {response.status_code}: {response.text[:300]}")
            try:
                return parse_completion(response.json())
            except json.JSONDecodeError as exc:
                raise LLMError("response was not JSON") from exc
        raise LLMError(f"gave up after {self._settings.max_retries + 1} attempts: {last_error}")

    def _delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), 60.0)
            except ValueError:
                pass
        return self._backoff * (2 ** (attempt - 1)) * (1 + random.random() * 0.25)


class _StreamUnsupported(Exception):
    pass


class _StreamRejected(Exception):
    """The provider refused the model's tool call partway through a stream (code tool_use_failed)."""


def read_stream(lines: Any) -> dict[str, Any]:
    """Rebuild a chat completion from OpenAI-style server-sent events, feeding the live view as it goes."""
    from . import live

    content: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    for line in lines:
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            error = chunk["error"]
            if isinstance(error, dict) and error.get("code") == "tool_use_failed":
                # Groq sends a malformed tool call as an error event inside a 200 stream: the model can fix it
                message = str(error.get("message") or "the tool call was invalid")
                raise _StreamRejected(message.replace(
                    "Tool call validation failed: tool call validation failed: ", "")[:400])
            raise LLMError(f"stream error: {str(error)[:300]}")
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            text = delta.get("content")
            if text:
                content.append(text)
                live.delta(text)
            for raw in delta.get("tool_calls") or []:
                slot = calls.setdefault(int(raw.get("index") or 0), {"id": None, "name": "", "arguments": ""})
                if raw.get("id"):
                    slot["id"] = raw["id"]
                fn = raw.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                    live.delta(tool=slot["name"])
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]
    message: dict[str, Any] = {"content": "".join(content) or None}
    if calls:
        message["tool_calls"] = [{"id": c["id"], "function": {"name": c["name"], "arguments": c["arguments"]}}
                                 for _, c in sorted(calls.items())]
    return {"choices": [{"message": message}], "usage": usage}


def _model_ids(body: Any) -> set[str]:
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        data = body.get("models") if isinstance(body, dict) else None
    ids: set[str] = set()
    for item in data or []:
        if isinstance(item, dict):
            for key in ("id", "name"):
                if isinstance(item.get(key), str):
                    ids.add(item[key])
    return ids



def _is_anthropic(base_url: str) -> bool:
    """Anthropic's OpenAI-compatible endpoint: newer Claude models refuse `temperature`, and its model
    list wants the key in `x-api-key` rather than a bearer token."""
    from urllib.parse import urlparse

    return (urlparse(base_url).hostname or "").endswith("anthropic.com")


def check_model(settings: LLMSettings, transport: httpx.BaseTransport | None = None,
                timeout_s: float = 20.0) -> tuple[bool, str]:
    """Ask the provider whether the configured model exists for this key.

    Uses the OpenAI-compatible model list, so a retired or misspelt model name is caught before a
    run starts instead of failing every run on its first step. Returns (ok, detail); the detail
    never contains the key.
    """
    headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
    if settings.api_key and _is_anthropic(settings.base_url):
        headers = {"x-api-key": settings.api_key, "anthropic-version": "2023-06-01"}
    try:
        with httpx.Client(base_url=settings.base_url.rstrip("/") + "/", headers=headers, timeout=timeout_s,
                          transport=transport) as http:
            response = http.get("models")
    except httpx.HTTPError as exc:
        return False, f"could not reach {settings.base_url} ({exc.__class__.__name__})"
    if response.status_code in (401, 403):
        return False, f"the provider rejected the API key (HTTP {response.status_code})"
    if response.status_code >= 400:
        return False, f"listing models failed (HTTP {response.status_code})"
    try:
        ids = _model_ids(response.json())
    except json.JSONDecodeError:
        return False, "the model list was not JSON"
    wanted = settings.model
    if any(i == wanted or i == f"models/{wanted}" or i.removeprefix("models/") == wanted for i in ids):
        return True, f"model {wanted} is available"
    near = sorted(i.removeprefix("models/") for i in ids)[:12]
    return False, f"model {wanted!r} is not offered for this key; available: {', '.join(near) or 'none listed'}"


class UnavailableClient:
    """Stands in when no model is configured. Runs that never need the model still complete."""

    model = "none"

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        raise LLMError("a model is needed for this step but GUARDIAN_LLM_API_KEY is not set")


def is_scripted(client: Any) -> bool:
    """True for a client that replays recorded replies (no provider, so no cost)."""
    return str(getattr(client, "model", "")).startswith("scripted")


class ScriptedClient:
    """Returns pre-written responses in order. For tests and offline demos; never claims to be a live model."""

    def __init__(self, script: list[dict[str, Any]], model: str = "scripted"):
        self.model = model
        self._script = list(script)
        self.requests: list[list[dict[str, Any]]] = []

    @classmethod
    def from_file(cls, path: Path) -> "ScriptedClient":
        return cls(json.loads(path.read_text()), model=f"scripted:{path.name}")

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        self.requests.append(messages)
        if not self._script:
            raise LLMError("script exhausted")
        item = self._script.pop(0)
        return LLMResponse(
            content=item.get("content"),
            tool_calls=[
                ToolCall(id=f"call_{i}_{uuid.uuid4().hex[:6]}", name=c["name"], arguments=c.get("arguments", {}))
                for i, c in enumerate(item.get("tool_calls", []))
            ],
            input_tokens=int(item.get("input_tokens", 0)),
            output_tokens=int(item.get("output_tokens", 0)),
            rejected=item.get("rejected"),
        )


class FailoverClient:
    """Uses `primary` until it fails after its own retries, then `secondary` for the rest of the run.

    For work that cannot start again from the top, such as an incident in progress. `on_failover`
    is told why, so the switch is in the trace.
    """

    def __init__(self, primary: LLMClient, secondary: LLMClient, on_failover=None):
        self.primary, self.secondary = primary, secondary
        self.model = primary.model
        self.on_failover = on_failover
        self.failed_over = False

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        if not self.failed_over:
            try:
                return self.primary.complete(messages, tools)
            except LLMError as exc:
                self.failed_over = True
                self.model = self.secondary.model
                if self.on_failover:
                    self.on_failover(str(exc), self.secondary.model)
        return self.secondary.complete(messages, tools)


class RecordingClient:
    def __init__(self, inner: LLMClient, path: Path):
        self.inner = inner
        self.model = inner.model
        self.path = path
        self._items: list[dict[str, Any]] = []

    def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
        response = self.inner.complete(messages, tools)
        self._items.append(response.to_script())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._items, indent=2))
        return response
