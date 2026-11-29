"""Claude through Anthropic's OpenAI-compatible endpoint, Guardian's fallback model."""

import json

import httpx

from guardian.config import LLMSettings
from guardian.llm import OpenAICompatClient, check_model

TOOLS = [{"type": "function", "function": {"name": "finish", "description": "done",
          "parameters": {"type": "object", "properties": {}}}}]


def _settings(url):
    return LLMSettings(base_url=url, model="claude-sonnet-5-5", api_key="test-key")


def test_no_temperature_for_anthropic_but_kept_elsewhere():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"}}],
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    for url in ("https://api.anthropic.com/v1", "https://api.groq.com/openai/v1"):
        OpenAICompatClient(_settings(url), transport=httpx.MockTransport(handler), stream="off").complete(
            [{"role": "user", "content": "x"}], TOOLS)
    assert "temperature" not in seen[0]
    assert seen[1]["temperature"] == 0


def test_model_list_uses_x_api_key_for_anthropic():
    headers = {}

    def handler(request):
        headers.update(request.headers)
        return httpx.Response(200, json={"data": [{"id": "claude-sonnet-5-5"}]})

    ok, detail = check_model(_settings("https://api.anthropic.com/v1"), transport=httpx.MockTransport(handler))
    assert ok, detail
    assert headers["x-api-key"] == "test-key" and "authorization" not in headers
