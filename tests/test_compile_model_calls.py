"""Compile call boundaries, exercised with SDK responses or isolated fixtures."""

from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import openai
import pytest
import yaml

from scripts import compile, relate
from sample_data import SAMPLE_ONTOLOGY_RESPONSE, SAMPLE_SUMMARY_RESPONSE


@pytest.mark.parametrize("module", [compile, relate])
@pytest.mark.parametrize("status,code,expected_requests", [
    (402, "insufficient_balance_error", 1),
    (429, "insufficient_quota", 1),
    (429, "rate_limit_exceeded", 3),
])
def test_provider_retry_budget(module, status, code, expected_requests, monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status, json={"error": {"code": code}})

    sdk = openai.OpenAI
    transport = httpx.MockTransport(respond)
    with httpx.Client(transport=transport) as http:
        monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: sdk(http_client=http, **kwargs))
        monkeypatch.setattr(module, "_load_env", lambda: None)
        monkeypatch.setenv("OPENAI_API_KEY", "test-only")
        monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost/v1")
        monkeypatch.setattr(module.time, "sleep", lambda _: None)
        with pytest.raises(openai.APIStatusError):
            module.llm_call(module.get_llm_client(), "model", "system", "user")
    assert len(requests) == expected_requests


def test_entity_quota_marks_compile_failed(patch_compile_paths, patch_relate_paths,
                                          project_dir, mock_llm_client, monkeypatch, capsys):
    doc = "doc_20261124_001"
    meta = project_dir / "raw" / f"{doc}.meta.yaml"
    meta.write_text(yaml.safe_dump({"id": doc, "status": "raw"}), encoding="utf-8")
    (project_dir / "raw" / f"{doc}.txt").write_text("test", encoding="utf-8")
    monkeypatch.setattr(compile, "llm_call", Mock(side_effect=[
        SAMPLE_SUMMARY_RESPONSE, SAMPLE_ONTOLOGY_RESPONSE
    ]))
    denied = openai.APIStatusError(
        "private-provider-detail", response=httpx.Response(
            402, request=httpx.Request("POST", "http://localhost/v1/chat/completions")
        ), body={"error": {"code": "insufficient_balance_error"}},
    )
    mock_llm_client.chat.completions.create.side_effect = denied
    monkeypatch.setattr(relate.time, "sleep", lambda _: None)
    # Isolate the legacy subprocess path as well. Its real nonzero exit on
    # a relation 402 is exercised in the local HTTP benchmark.
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: CompletedProcess([], 1, "", "HTTP 402"))

    success = compile.compile_doc(doc, mock_llm_client, "summary", "ontology")
    assert not success
    row = yaml.safe_load(meta.read_text(encoding="utf-8"))
    assert row["status"] == "error"
    assert row["error_message"] == "insufficient_quota"
    assert "private-provider-detail" not in capsys.readouterr().out
    assert mock_llm_client.chat.completions.create.call_count == 1


def test_invalid_json_has_no_backoff_after_last_attempt(mock_llm_client, monkeypatch):
    mock_llm_client.chat.completions.create.return_value.choices[0].message.content = "invalid"
    sleep = Mock()
    monkeypatch.setattr(compile.time, "sleep", sleep)
    with pytest.raises((ValueError, RuntimeError)):
        compile.llm_call(mock_llm_client, "m", "system", "user")
    assert [call.args for call in sleep.call_args_list] == [(5,), (10,)]


def test_comparison_disabled_keeps_empty_doc_edges(patch_relate_paths, project_dir,
                                                  monkeypatch, mock_llm_client):
    (project_dir / "wiki/doc.summary.yaml").write_text("abstract: test", encoding="utf-8")
    (project_dir / "wiki/index.yaml").write_text(
        "documents: [{id: doc}, {id: other}]", encoding="utf-8"
    )
    monkeypatch.setenv("RELATE_MAX_COMPARE", "0")
    provider = Mock(return_value={"relations": []})
    monkeypatch.setattr(relate, "llm_call", provider)
    assert relate.detect_relations("doc", mock_llm_client, "rel") == []
    provider.assert_not_called()


def test_fewer_than_two_distinct_terms_removes_obsolete_entity_edges(
    patch_relate_paths, project_dir, monkeypatch, mock_llm_client
):
    (project_dir / "wiki/doc.summary.yaml").write_text("abstract: test", encoding="utf-8")
    (project_dir / "wiki/index.yaml").write_text(
        "documents: [{id: doc, ontology_terms: [A, A]}]", encoding="utf-8"
    )
    other_edge = {"source": "X", "target": "Y", "doc_id": "other"}
    edges = [{"source": "A", "target": "B", "doc_id": "doc"}, other_edge]
    relate.ENTITY_RELATIONS_FILE.write_text(yaml.safe_dump({"edges": edges}), encoding="utf-8")
    provider = Mock(return_value={"relations": []})
    monkeypatch.setattr(relate, "llm_call", provider)
    assert relate.extract_entity_relations("doc", mock_llm_client, "rel") == []
    provider.assert_not_called()
    data = yaml.safe_load(relate.ENTITY_RELATIONS_FILE.read_text(encoding="utf-8"))
    assert data["edges"] == [other_edge]


def test_background_compiles_into_requested_library_with_its_configured_models(
    patch_compile_paths, patch_relate_paths, project_dir, monkeypatch, mock_llm_client
):
    from app.utils.background import compile_then_relate

    other_library = project_dir / "another-library"
    other_library.mkdir()
    sentinel = other_library / "entity_relations.yaml"
    monkeypatch.setattr(relate, "ONTOLOGY_DIR", other_library)
    monkeypatch.setattr(relate, "ENTITY_RELATIONS_FILE", sentinel)
    monkeypatch.setattr(compile, "get_llm_client", lambda: mock_llm_client)
    monkeypatch.setattr(relate, "get_llm_client", lambda: mock_llm_client)
    monkeypatch.setenv("RELATE_MODEL", "different-environment-model")
    doc = "doc_new"
    (project_dir / f"raw/{doc}.txt").write_text("test", encoding="utf-8")
    meta = project_dir / f"raw/{doc}.meta.yaml"
    meta.write_text(yaml.safe_dump({"id": doc, "status": "raw"}), encoding="utf-8")
    (project_dir / "wiki/index.yaml").write_text("documents: [{id: peer}]", encoding="utf-8")
    calls = []

    def reply(client, model, system, user):
        calls.append((model, system))
        return {
            compile.SUMMARY_SYSTEM: SAMPLE_SUMMARY_RESPONSE,
            compile.ONTOLOGY_SYSTEM: SAMPLE_ONTOLOGY_RESPONSE,
            relate.RELATE_SYSTEM: {"relations": [{"target_doc_id": "peer", "type": "same_topic",
                                                  "confidence": 0.9}]},
            relate.ENTITY_SYSTEM: {"relations": [{"source": "岸桥远控", "target": "5G专网",
                                                 "type": "depends_on", "confidence": 0.9}]},
        }[system]

    monkeypatch.setattr(compile, "llm_call", reply)
    monkeypatch.setattr(relate, "llm_call", reply)
    settings = SimpleNamespace(compile_model="background-compile", relate_model="background-relate")
    from api.publish_binding import PublishError
    from test_publish_locks_and_binding import snapshot

    before = snapshot(project_dir)
    with pytest.raises(PublishError, match="^legacy_app_write_disabled$"):
        compile_then_relate(doc, project_dir, settings)
    assert not calls and snapshot(project_dir) == before and not sentinel.exists()
    monkeypatch.setattr(relate, "ONTOLOGY_DIR", project_dir / "meta/ontology")
    monkeypatch.setattr(relate, "ENTITY_RELATIONS_FILE", project_dir / "meta/ontology/entity_relations.yaml")
    monkeypatch.setenv("COMPILE_MODEL", "different-compile-model")
    assert compile.compile_doc(doc, mock_llm_client, settings.compile_model, settings.compile_model,
                               relate_model=settings.relate_model)
    assert yaml.safe_load(meta.read_text(encoding="utf-8"))["status"] == "compiled"
    assert calls == [
        ("background-compile", compile.SUMMARY_SYSTEM), ("background-compile", compile.ONTOLOGY_SYSTEM),
        ("background-relate", relate.RELATE_SYSTEM), ("background-relate", relate.ENTITY_SYSTEM),
    ]
    assert not sentinel.exists()
    data = yaml.safe_load((project_dir / "meta/ontology/entity_relations.yaml").read_text(encoding="utf-8"))
    assert [(e["doc_id"], e["type"]) for e in data["edges"]] == [(doc, "depends_on")]
