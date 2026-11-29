import json

import httpx
import pytest

from guardian.config import LLMSettings
from guardian.llm import LLMError, OpenAICompatClient, RecordingClient, ScriptedClient, check_model

SETTINGS = LLMSettings(base_url="https://llm.example/v1", api_key="k-123456", model="m", max_retries=3)

OK_BODY = {
    "choices": [{"message": {"content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\": \"a.py\"}"}},
        {"id": "c2", "type": "function", "function": {"name": "run_tests", "arguments": "not json"}},
    ]}}],
    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
}


def client_with(responses, sleeps=None):
    calls = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer k-123456"
        item = next(calls)
        if isinstance(item, Exception):
            raise item
        return item

    return OpenAICompatClient(SETTINGS, transport=httpx.MockTransport(handler), sleep=(sleeps.append if sleeps is not None else lambda s: None))


def test_parses_tool_calls_and_usage():
    response = client_with([httpx.Response(200, json=OK_BODY)]).complete([], [])
    assert [c.name for c in response.tool_calls] == ["read_file", "run_tests"]
    assert response.tool_calls[0].arguments == {"path": "a.py"}
    assert response.tool_calls[1].arguments == "not json"  # kept raw so the tool layer can reject it
    assert (response.input_tokens, response.output_tokens) == (100, 20)


def test_retries_rate_limits_server_errors_and_timeouts():
    sleeps = []
    client = client_with([
        httpx.Response(429, headers={"retry-after": "3"}),
        httpx.Response(503),
        httpx.ReadTimeout("slow"),
        httpx.Response(200, json=OK_BODY),
    ], sleeps)
    assert client.complete([], []).tool_calls
    assert sleeps[0] == 3.0 and len(sleeps) == 3


def test_gives_up_after_max_retries():
    client = client_with([httpx.Response(500)] * 4)
    with pytest.raises(LLMError, match="gave up after 4 attempts"):
        client.complete([], [])


def _capture_payloads(settings):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=OK_BODY)

    return OpenAICompatClient(settings, transport=httpx.MockTransport(handler)), seen


def test_output_token_cap_is_sent_only_when_configured():
    client, seen = _capture_payloads(SETTINGS)
    client.complete([], [])
    assert "max_tokens" not in seen[0]
    capped = LLMSettings(base_url="https://llm.example/v1", api_key="k-123456", model="m", max_output_tokens=900)
    client, seen = _capture_payloads(capped)
    client.complete([], [])
    assert seen[0]["max_tokens"] == 900


def test_final_error_keeps_the_providers_explanation():
    limit = {"error": {"message": "Rate limit reached for model m on tokens per day (TPD): Limit 200000, Used 199000",
                       "type": "tokens", "code": "rate_limit_exceeded"}}
    client = client_with([httpx.Response(429, json=limit)] * 4)
    with pytest.raises(LLMError, match=r"gave up after 4 attempts: HTTP 429: Rate limit reached .* \(TPD\)"):
        client.complete([], [])


def test_gemini_style_list_errors_are_explained_too():
    busy = [{"error": {"code": 503, "message": "This model is currently experiencing high demand."}}]
    client = client_with([httpx.Response(503, json=busy)] * 4)
    with pytest.raises(LLMError, match="HTTP 503: This model is currently experiencing high demand"):
        client.complete([], [])


def test_client_errors_are_not_retried():
    client = client_with([httpx.Response(401, text="bad key")])
    with pytest.raises(LLMError, match="HTTP 401"):
        client.complete([], [])


def test_tool_use_failed_is_returned_as_a_rejection_not_raised():
    body = {"error": {"message": "Tool call validation failed: tool call validation failed: parameters for tool "
                                 "run_tests did not match schema: errors: [`/selector`: expected string, but got null]",
                      "type": "invalid_request_error", "code": "tool_use_failed", "failed_generation": "{...}"}}
    response = client_with([httpx.Response(400, json=body)]).complete([], [])
    assert response.tool_calls == [] and response.rejected.startswith("parameters for tool run_tests")
    assert response.to_script()["rejected"] == response.rejected


def test_tool_use_failed_inside_a_stream_is_a_rejection_not_an_error(monkeypatch):
    # Groq reports a malformed tool call as an error event in a 200 event stream
    from guardian import live
    monkeypatch.setattr(live, "current", lambda: object())
    error = {"message": "Tool call validation failed: tool call validation failed: parameters for tool run_tests "
                        "did not match schema: errors: [`/selector`: expected string, but got null]",
             "type": "invalid_request_error", "code": "tool_use_failed"}
    body = f"data: {json.dumps({'error': error})}\n\ndata: [DONE]\n\n"
    response = client_with([httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})]).complete([], [])
    assert response.tool_calls == [] and response.rejected.startswith("parameters for tool run_tests")


def test_other_stream_errors_still_raise(monkeypatch):
    from guardian import live
    monkeypatch.setattr(live, "current", lambda: object())
    body = 'data: {"error": {"message": "boom", "code": "internal"}}\n\n'
    client = client_with([httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})])
    with pytest.raises(LLMError, match="stream error"):
        client.complete([], [])


def test_other_bad_requests_still_raise():
    client = client_with([httpx.Response(400, json={"error": {"code": "context_length_exceeded", "message": "x"}})])
    with pytest.raises(LLMError, match="HTTP 400"):
        client.complete([], [])


def test_missing_key_is_reported_up_front():
    with pytest.raises(LLMError, match="GUARDIAN_LLM_API_KEY"):
        OpenAICompatClient(LLMSettings(base_url="https://x/v1", api_key=None, model="m"))


def _models(status, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status)
    return httpx.MockTransport(handler)


def test_check_model_finds_configured_model():
    ok, detail = check_model(SETTINGS, transport=_models(200, {"data": [{"id": "other"}, {"id": "m"}]}))
    assert ok and "available" in detail


def test_check_model_accepts_gemini_style_ids():
    settings = LLMSettings(base_url="https://g.example/v1", api_key="k", model="gemini-x")
    ok, _ = check_model(settings, transport=_models(200, {"data": [{"id": "models/gemini-x"}]}))
    assert ok


def test_check_model_reports_retired_model_and_alternatives():
    ok, detail = check_model(SETTINGS, transport=_models(200, {"data": [{"id": "new-model"}]}))
    assert not ok and "'m' is not offered" in detail and "new-model" in detail


def test_check_model_reports_rejected_key_without_leaking_it():
    ok, detail = check_model(SETTINGS, transport=_models(401))
    assert not ok and "rejected the API key" in detail and "k-123456" not in detail


def test_scripted_client_and_recording_roundtrip(tmp_path):
    script = [{"content": "hi", "tool_calls": [{"name": "give_up", "arguments": {"reason": "r"}}], "input_tokens": 5}]
    path = tmp_path / "rec.json"
    recorder = RecordingClient(ScriptedClient(script), path)
    recorder.complete([], [])
    replay = ScriptedClient.from_file(path)
    response = replay.complete([], [])
    assert response.tool_calls[0].name == "give_up" and response.input_tokens == 5
    with pytest.raises(LLMError, match="exhausted"):
        replay.complete([], [])
    assert json.loads(path.read_text())[0]["content"] == "hi"
