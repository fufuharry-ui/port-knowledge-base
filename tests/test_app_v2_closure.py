"""Legacy HTTP surface: real routing, isolated data and no model connections."""
import json
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from api import publish_transactions as tx
from api.publish_reader import active_snapshot
from api.runtime_guard import load_compile_runtime_config
from app.config import Settings, get_settings
from app.main import app
from test_publish_locks_and_binding import snapshot
from test_publish_store_and_allocations import legacy, put
from test_publish_new_version_and_dual_state import API, client


@contextmanager
def old_client(base, monkeypatch):
    monkeypatch.setenv("KB_BASE_DIR", str(base))
    settings = Settings()
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        app.dependency_overrides.pop(get_settings, None)


def test_settings_and_v1_compatibility(tmp_path, monkeypatch):
    with old_client(tmp_path, monkeypatch) as tc:
        assert tc.get("/health").status_code == 200
        assert not list(tmp_path.iterdir())
        legacy(tmp_path)
        assert tc.get(API + "docs").json()["total"] == 1
        assert tc.get(API + "docs/a").json()["title"] == "a"
        assert set(tc.get(API + "wiki/index").json()) == {"total_docs", "documents"}
        assert set(tc.get(API + "graph").json()) == {"edges", "nodes"}
        with patch("scripts.search.get_llm_client"), patch(
                "app.routers.search.search", return_value="streamed answer") as search:
            response = tc.get(API + "search/stream?q=foo")
        search.assert_called_once()
        assert "".join(json.loads(s[6:])["delta"] for s in response.text.splitlines()
                       if s.startswith("data: {")) == "streamed answer"


def test_http_projection_and_bound_reads(tmp_path, monkeypatch):
    legacy(tmp_path, ["compiled", "compiled", "error"])
    put(tmp_path / "meta/relations/knowledge_graph.yaml", {"edges": [dict(source="a", target="b")]})
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as main, old_client(tmp_path, monkeypatch) as tc:
        expected = {route: main.get(API + route).json() for route in ("docs", "docs/a", "graph", "wiki/index")}
        (tmp_path / "wiki/index.yaml").write_bytes(b"documents: []")
        before = snapshot(tmp_path)
        for route, body in expected.items():
            response = tc.get(API + route)
            assert response.status_code == 200 and response.json() == body
        assert {"write_busy", "active_job", "library_mode", "generation_id",
                "recent_unpublished_jobs"} <= expected["wiki/index"].keys()
        assert {"ingested_at", "latest_job", "searchable", "doc_version_id",
                "original_present", "approval_status", "compile_id"} <= expected["docs/a"].keys()
        assert tc.get(API + "graph/a/relations").json()["relations"][0]["type"] == "relates_to"
        assert not tc.get(API + "graph/b/relations").json()["relations"]
        assert tc.get(API + "ontology").status_code == 200
        for url in ("upload", "relate/a"):
            r = tc.post(API + url)
            assert r.status_code == 409 and r.json()["detail"]["code"] == "legacy_app_write_disabled"
        import scripts.search as search
        checks = []

        def candidates(query, index, **opts):
            snap = active_snapshot()
            assert index is snap.index and len(index["documents"]) == 2
            checks.append(snap)
            return index["documents"][:1]

        def answer(*args, **kwargs):
            assert active_snapshot() is checks[-1] and search.load_full_text("a") == "original-a"
            return "answer"

        provider = Mock()
        chunk = Mock()
        chunk.choices = [Mock()]
        chunk.choices[0].delta.content = "stream"
        provider.chat.completions.create.return_value = [chunk]
        with patch("scripts.logger.global_logger.log") as log, \
             patch.object(search, "get_llm_client", return_value=provider), \
             patch.object(search, "layer1_filter", candidates), \
             patch.object(search, "layer2_score", return_value=[]), \
             patch.object(search, "layer3_answer", answer):
            assert tc.post(API + "search", json={"query": "q"}).json()["answer"] == "answer"
            assert "answ" in tc.get(API + "search/stream?q=q").text
            assert "stream" in tc.post(API + "qa", json={"query": "q"}).text
            assert "original-a" in provider.chat.completions.create.call_args.kwargs["messages"][1]["content"]
            assert len(checks) == 3
            log.assert_not_called()
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("condition", ["corrupt", "intent", "scheduled", "intake", "probe"])
def test_fail_closed_without_recovering(tmp_path, condition, monkeypatch):
    legacy(tmp_path)
    tx.bootstrap(tmp_path, seed_mode="empty")
    cfg = load_compile_runtime_config(tmp_path)
    m = tx.prepare_manifest(tmp_path, "new_version", "a")
    if condition == "scheduled":
        tx.allocate(tmp_path, tx.stage_transaction(tmp_path, cfg, m), m)
    elif condition == "intent":
        tx.write_staging_intent(tmp_path, m)
    elif condition == "intake":
        put(cfg.upload_intake_dir / "pending", {})
    elif condition == "probe":
        (cfg.transaction_dir / ".durable-probe").write_bytes(b"e005-durable-probe")
    else:
        put(tmp_path / "meta/published/current.yaml", {})
    before = snapshot(tmp_path)
    with old_client(tmp_path, monkeypatch) as tc:
        for route in ("docs", "docs/a", "wiki/index", "ontology", "graph", "graph/a/relations",
                      "search/stream?q=a", "search", "qa", "upload", "relate/a"):
            verb = "POST" if route in ("search", "qa", "upload", "relate/a") else "GET"
            r = tc.request(verb, API + route, json={"query": "test"})
            assert r.status_code == 503 and r.json() == {"detail": {"code": "recovery_required"}}
    assert snapshot(tmp_path) == before


def install_graph_compiler(base, monkeypatch):
    from test_publish_engine_e2e import install_offline_compiler
    install_offline_compiler(base, monkeypatch)
    provider = base / "openai.py"
    provider.write_text(provider.read_text(encoding="utf8").replace("ontology_nodes=[], relations=[]",
        """ontology_nodes=[dict(term="fresh", parent="root"), dict(term="leaf", parent="fresh")],
                    relations=([dict(target_doc_id="b", type="same_topic", confidence=0.91)]
                               if "target_doc_id" in kw["messages"][0]["content"] else
                               [dict(source="fresh", target="leaf", type="depends_on", confidence=0.92)])"""),
        encoding="utf8")


def test_controlled_worker_real_sandbox(tmp_path, monkeypatch):
    from api import publish_engine as engine
    from test_publish_new_version_and_dual_state import version
    install_graph_compiler(tmp_path, monkeypatch)
    legacy(tmp_path, ["compiled"] * 2)
    put(tmp_path / "seed.yaml", {"ontology_tree": [{"term": "root"}]})
    tx.bootstrap(tmp_path, seed_ontology=tmp_path / "seed.yaml")
    other = tmp_path / "other_library"
    other.mkdir()
    sentinel = other / "entity_relations.yaml"
    before = snapshot(tmp_path / "meta/ontology")
    build = engine.build_generation
    checked = []

    def inspect(snap, folder, m, upload):
        from api.publish_binding import read
        sandbox = folder / "sandbox"
        relation = read(sandbox / "meta/relations/a.relations.yaml")
        assert relation["doc_id"] == "a" and relation["relations"][0]["type"] == "same_topic"
        edge, = read(sandbox / "meta/ontology/entity_relations.yaml")["edges"]
        assert (edge["doc_id"], edge["type"]) == ("a", "depends_on")
        ontology = read(sandbox / "meta/ontology/a.ontology.yaml")
        assert ontology["doc_id"] == "a" and [n["term"] for n in ontology["ontology_nodes"]] == ["fresh", "leaf"]
        checked.append(m.job_id)
        return build(snap, folder, m, upload)

    monkeypatch.setattr(engine, "build_generation", inspect)
    with client(tmp_path) as tc:
        job = version(tc, "a", b"worker")
    assert checked == [job["job_id"]] and not sentinel.exists()
    assert snapshot(tmp_path / "meta/ontology") == before
