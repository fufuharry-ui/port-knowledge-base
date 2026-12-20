import json
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import APIStatusError

from api import main
from api.compile_jobs import classify_compile_error
from api.compile_transactions import public_doc_error_code
from scripts import search


def provider_error(status=402, body=None):
    return APIStatusError(
        "provider request detail for diagnostics only",
        response=httpx.Response(status, request=httpx.Request("POST", "https://example.invalid")),
        body=body,
    )


@pytest.mark.parametrize("kind", ["text", "stream", "json"])
@pytest.mark.parametrize("error", [
    provider_error(),
    provider_error(429, {"code": "insufficient_quota"}),
    provider_error(429, {"error": {"type": "insufficient_balance_error"}}),
])
def test_quota_stops_model_calls_without_backoff(kind, error, monkeypatch):
    client = MagicMock()
    client.chat.completions.create.side_effect = error
    sleep = MagicMock()
    monkeypatch.setattr(search.time, "sleep", sleep)
    with pytest.raises(APIStatusError) as caught:
        if kind == "stream":
            list(search.llm_call_text_stream(client, "m", "s", "u"))
        elif kind == "text":
            search.llm_call_text(client, "m", "s", "u")
        else:
            search.llm_call_json(client, "m", "s", "u")
    assert caught.value is error
    assert client.chat.completions.create.call_count == 1
    sleep.assert_not_called()


def test_transient_rate_limit_still_retries(monkeypatch):
    client = MagicMock()
    reply = MagicMock()
    reply.choices[0].message.content = "ok"
    client.chat.completions.create.side_effect = [provider_error(429), reply]
    monkeypatch.setattr(search.time, "sleep", lambda _: None)
    assert search.llm_call_text(client, "m", "s", "u") == "ok"


@pytest.mark.parametrize("api_path", ["/search/stream", "/qa"])
@pytest.mark.parametrize("failed_stage", ["score", "answer"])
def test_stream_quota_returns_safe_message_and_terminator(api_path, failed_stage, monkeypatch):
    docs = [{"id": "doc_fixture", "title": "演练协议"}]
    scoring, answer = MagicMock(return_value=docs), MagicMock()
    (scoring if failed_stage == "score" else answer).side_effect = provider_error()
    monkeypatch.setattr(main, "get_llm_client", MagicMock())
    monkeypatch.setattr(main, "_load_index", lambda: {"documents": docs})
    monkeypatch.setattr(main, "_load_ontology", lambda: {})
    monkeypatch.setattr(main, "layer1_filter", MagicMock(return_value=docs))
    monkeypatch.setattr(main, "layer2_score", scoring)
    monkeypatch.setattr(main, "layer3_answer_stream", answer)
    monkeypatch.setattr(main, "load_contradictions", lambda: {})
    client = TestClient(main.create_app(allow_unmanaged=True))
    if api_path == "/qa":
        response = client.post("/api/v1/qa", json={"query": "周期"})
    else:
        response = client.get("/api/v1/search/stream", params={"q": "周期"})
    payloads = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    events = [json.loads(line) for line in payloads if line != "[DONE]"]
    content = "".join(event.get("delta", event.get("text", "")) for event in events)
    assert "额度" in content
    assert "diagnostics" not in content
    assert payloads[-1] == "[DONE]" if api_path != "/qa" else events[-1]["type"] == "done"
    if failed_stage == "score":
        answer.assert_not_called()


def test_sync_quota_keeps_api_contract_without_exposing_provider_detail(monkeypatch):
    monkeypatch.setattr(main, "get_llm_client", MagicMock())
    monkeypatch.setattr(main, "search", MagicMock(side_effect=provider_error()))
    client = TestClient(main.create_app(allow_unmanaged=True))
    result = client.post("/api/v1/search", json={"query": "周期"}).json()
    assert result["sources"] == []
    assert "额度" in result["answer"] and "diagnostics" not in result["answer"]


@pytest.mark.parametrize("diagnostic", [
    "Error code: 402 - Payment Required",
    "RateLimitError: {'error': {'code': 'insufficient_quota'}}",
    "provider error: insufficient_balance_error",
])
def test_worker_quota_marker_survives_public_projection(diagnostic):
    code = classify_compile_error(diagnostic)
    assert code == "model_quota"
    assert public_doc_error_code(code) == code
