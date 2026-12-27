"""Synthetic-only workspace and generation cache regression tests."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import gc
import json
import logging
import queue
import subprocess
import sys
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock, call

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api import main, workspace_orchestrator as w
from api.publish_binding import PublishError
from api.publish_reader import active_snapshot, bind_snapshot
from api.publish_store import PUB
from scripts import search as s
from test_publish_engine_e2e import library


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    s._doc_vec_cache_reset()
    s._layer2_cache_reset()
    monkeypatch.setattr(main, "get_llm_client", Mock(side_effect=AssertionError("unexpected model")))
    monkeypatch.setattr(s._CANONICAL_EMBEDDING_CLIENT, "get_embedding", Mock(side_effect=AssertionError("offline")))
    yield
    s._doc_vec_cache_reset()
    s._layer2_cache_reset()


DOCS = [dict(id="a", text="body")]
TURN = "/api/v1/workspace/turn"
OVERVIEW = "/api/v1/workspace/overview"


def canonical():
    client = object.__new__(s._CANONICAL_EMBEDDING_CLIENT)
    client.api_key, client.base_url, client.model = "offline-secret", "https://local.invalid/v1", "m"
    client.get_embedding = Mock(return_value=[1, 2])
    return client


def snapshot(gen="G1"):
    return NS(cache_scope=("library", gen, "hash"),
              documents={"a": dict(status="compiled", doc_version_id="V1", compile_id="C1")})


@pytest.mark.parametrize("snap", [snapshot(), None], ids=["v2_active", "explicit_test"])
def test_empty_base_url_embeds_without_shared_cache(snap, monkeypatch):
    monkeypatch.setenv("EMBEDDING_API_KEY", "offline-secret")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "")
    embed = Mock(return_value=[1, 2])
    monkeypatch.setattr(s._CANONICAL_EMBEDDING_CLIENT, "get_embedding", embed)
    cache_get = Mock(wraps=s._DOC_VEC_CACHE.get)
    monkeypatch.setattr(s._DOC_VEC_CACHE, "get", cache_get)

    with bind_snapshot(snap):
        for _ in range(2):
            engine = s.VectorEngine(DOCS, cache_scope=("test",) if snap is None else None)
            assert engine.client.base_url == ""
            assert engine.search("q") == {"a": pytest.approx(1)}
            assert len(s._DOC_VEC_CACHE) == 0
    assert embed.call_args_list == [call("q"), call("body")] * 2
    cache_get.assert_not_called()


@pytest.mark.parametrize("url", ["ftp://secret", "http:///secret", "https://secret@host", "http://host?secret",
                                 "http://host#secret", "https://u:secret@host", "https://[secret", "http://h:bad",
                                 "   ", None, b""])
def test_endpoint_preflight_no_call_or_log(url, caplog):
    c = canonical()
    c.base_url = url
    assert s.VectorEngine(DOCS, c).search("q") == {}
    c.get_embedding.assert_not_called()
    assert "secret" not in caplog.text
    assert caplog.record_tuples == [
        ("scripts.search", logging.WARNING, "Embedding 服务地址不合法，已跳过向量检索")
    ]


def test_conflict_precedes_query_and_real_namespace():
    c, snap = canonical(), snapshot()
    with bind_snapshot(snap):
        with pytest.raises(s.CacheScopeConflict, match="cache_scope_conflict"):
            s.VectorEngine(DOCS, c, cache_scope=("other",))
        for k in ("compile_id", "doc_version_id"):
            with pytest.raises(s.CacheScopeConflict, match="candidate_version_conflict"):
                s.VectorEngine(DOCS + [dict(id="a", **{k: None})], c).search("q")
        c.get_embedding.assert_not_called()
        for _ in range(2):
            assert s.VectorEngine(DOCS, c).search("q")["a"] == pytest.approx(1)
        assert c.get_embedding.call_count == 3
        key, = s._DOC_VEC_CACHE
        assert key[:4] == ("v2", *snap.cache_scope)
        assert "offline-secret" not in repr(key)
        for k, value in (("api_key", "second"), ("model", "m2"), ("base_url", "https://local.invalid/v2")):
            setattr(c, k, value)
            s.VectorEngine(DOCS, c).search("q")
        s.VectorEngine([dict(id="a", text="updated")], c).search("q")
        snap.documents["a"]["compile_id"] = "C2"
        s.VectorEngine(DOCS, c).search("q")
        snap.documents["a"]["status"] = "raw"
        s.VectorEngine(DOCS, c).search("q")
        s.VectorEngine(DOCS, Mock(get_embedding=Mock(return_value=[1, 2]))).search("q")
        assert len(s._DOC_VEC_CACHE) == 6
    with bind_snapshot(snapshot("G2")):
        s.VectorEngine(DOCS, c).search("q")
        assert len(s._DOC_VEC_CACHE) == 7


@pytest.mark.parametrize("invalid", [[], None, [True], ["1"], [float("nan")], [float("inf")], [0, 0], [1]*4097])
def test_vector_validation_negative_local_only(invalid):
    c = Mock()
    c.get_embedding.side_effect = [invalid, [1], invalid, [1], [1], [1]]
    engine = s.VectorEngine(DOCS, c, cache_scope=("test",))
    assert not any(engine.search("q") for _ in range(3))
    assert c.get_embedding.call_count == 4 and not s._DOC_VEC_CACHE
    assert s.VectorEngine(DOCS, c, cache_scope=("test",)).search("q") == {"a": 1}
    assert s.cosine_similarity([1], [1, 2]) == 0


def test_weakref_cleanup_during_locked_gc():
    # Run in a bounded process so a regression cannot wedge the full test run.
    code = """
import gc
from scripts import search

class Client:
    pass

gc.disable()
client = Client()
client.cycle = client
key = id(client)
search._client_token(client)
del client
assert key in search._EXPLICIT_CLIENT_TOKENS
with search._CACHE_LOCK:
    gc.collect()
assert key not in search._EXPLICIT_CLIENT_TOKENS
"""
    subprocess.run([sys.executable, "-B", "-c", code], check=True, timeout=15)


def test_explicit_identity_weakref_dim_lru():
    class Client:
        def __init__(self):
            self.get_embedding = Mock(return_value=[1])

        def __eq__(self, other):
            return True

    class NoWeak:
        __slots__ = ()

        def get_embedding(self, text):
            return [1]

    def run(client, docs=DOCS):
        return s.VectorEngine(docs, client, cache_scope=("test",)).search("q")

    a, b = Client(), Client()
    run(NoWeak())
    assert not s._DOC_VEC_CACHE
    run(a)
    run(a)
    run(b)
    assert a.get_embedding.call_count == 3 and b.get_embedding.call_count == 2
    identity = id(b)
    del b
    gc.collect()
    assert identity not in s._EXPLICIT_CLIENT_TOKENS
    a.get_embedding.return_value = [0, 1]
    run(a, [dict(id="a", embedding=[1], text="body")])
    assert a.get_embedding.call_count == 5
    run(a, [dict(id=str(i), text="body") for i in range(257)])
    assert len(s._DOC_VEC_CACHE) == 256 and all(k[0] == "explicit_test" for k in s._DOC_VEC_CACHE)


@pytest.mark.parametrize("outcome", ["ok", "reset", "cancel", "error"])
def test_single_flight_waiter_cancel_and_wakeup(outcome):
    entered, release, stop, producer_stop = [threading.Event() for _ in range(4)]

    def embed(text):
        if text == "body":
            entered.set()
            assert release.wait(4)
            if outcome == "error":
                raise TimeoutError()
        return [1]

    client = Mock(get_embedding=Mock(side_effect=embed))

    def run(event):
        return s.VectorEngine(DOCS, client, cache_scope=("s",)).search("q", cancel_event=event)

    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(run, producer_stop)
        try:
            assert entered.wait(2)
            signal, = s._DOC_VEC_INFLIGHT.values()
            waiter = pool.submit(run, stop)
            second = pool.submit(run, None)
            deadline = time.monotonic() + 2
            while client.get_embedding.call_count < 4 and time.monotonic() < deadline:
                time.sleep(.01)
            stop.set()
            with pytest.raises(s.WorkspaceCancelled):
                waiter.result(timeout=1)
            if outcome == "reset":
                s._doc_vec_cache_reset()
                assert signal.is_set() and second.result(timeout=1) == {}
            if outcome == "cancel":
                producer_stop.set()
        finally:
            release.set()
        if outcome in ("cancel", "error"):
            with pytest.raises(s.WorkspaceCancelled if outcome == "cancel" else TimeoutError):
                first.result(timeout=1)
        else:
            assert first.result(timeout=1)
        assert signal.is_set() and not s._DOC_VEC_INFLIGHT
        assert bool(second.result(timeout=1)) == bool(s._DOC_VEC_CACHE) == (outcome == "ok")
        assert client.get_embedding.call_count == 4


def test_inflight_saturation_computes_65th_without_displacing_owners():
    ready = threading.Barrier(65, timeout=10)
    release = threading.Event()

    def hold_slot():
        ready.wait()
        assert release.wait(10)
        return (1,)

    with ThreadPoolExecutor(65) as pool:
        owners = [pool.submit(s._shared_vector, ("slot", i), 1, hold_slot, None) for i in range(64)]
        try:
            ready.wait()
            with s._CACHE_LOCK:
                slots = s._DOC_VEC_INFLIGHT.copy()
            assert len(slots) == 64

            def embed(text):
                with s._CACHE_LOCK:
                    assert s._DOC_VEC_INFLIGHT == slots
                return [1]

            client = Mock(get_embedding=Mock(side_effect=embed))
            engine = s.VectorEngine(DOCS, client, cache_scope=("saturated",))
            assert pool.submit(engine.search, "q").result(timeout=2) == {"a": 1.0}
            assert [call.args[0] for call in client.get_embedding.call_args_list] == ["q", "body"]
            assert not s._DOC_VEC_CACHE and all(not event.is_set() for event in slots.values())
        finally:
            release.set()
        assert all(task.result(timeout=2) == (1,) for task in owners)
    assert not s._DOC_VEC_INFLIGHT and all(event.is_set() for event in slots.values())


@pytest.mark.parametrize("error", [TimeoutError, PublishError, s.CacheScopeConflict])
@pytest.mark.parametrize("stage", ["vector", "json", "stream", "ranking", "answer"])
def test_cancel_priority(monkeypatch, stage, error):
    stop, client = threading.Event(), Mock()

    def fail(*args, **kw):
        stop.set()
        raise error("snapshot_corrupt")

    client.chat.completions.create.side_effect = fail
    client.get_embedding.side_effect = fail
    monkeypatch.setattr("scripts.embedding_client.EmbeddingClient", lambda: client)
    options = dict(cancel_event=stop)
    with pytest.raises(s.WorkspaceCancelled if error is TimeoutError else error):
        if stage == "vector":
            s.layer1_filter("query", dict(documents=DOCS), **options)
        elif stage == "json":
            s.llm_call_json(client, "", "", "", **options)
        elif stage == "stream":
            list(s.llm_call_text_stream(client, "", "", "", **options))
        elif stage == "ranking":
            s.layer2_score("q", DOCS, client, "m", **options)
        else:
            list(s.layer3_answer_stream("q", DOCS, client, "m", {}, prepared_context=("x", "", DOCS), **options))


def test_stream_retry_compatibility_and_cancel(monkeypatch):
    def broken():
        yield NS(choices=[NS(delta=NS(content="once"))])
        raise TimeoutError()

    client, stop = Mock(), threading.Event()
    client.chat.completions.create.side_effect = lambda **kw: broken()
    stream = s.llm_call_text_stream(client, "", "", "", retry_after_first_token=False)
    assert next(stream) == "once"
    with pytest.raises(TimeoutError):
        next(stream)
    assert client.chat.completions.create.call_count == 1
    stop.set()
    with pytest.raises(s.WorkspaceCancelled):
        s._sleep_cancellable(60, stop)
    with pytest.raises(s.WorkspaceCancelled):
        s.VectorEngine(DOCS, client).search("q", cancel_event=stop)
    monkeypatch.setattr(s, "llm_call_text_stream", lambda *a, enable_thinking: iter(["ok"]))
    assert list(s.layer3_answer_stream("q", DOCS, client, "", {}, prepared_context=("x", "", DOCS),
                                       include_sources=False, contradictions=[], retry_after_first_token=False)) == ["ok"]


def clean():
    return dict(run_id="run", run_status="completed", persisted=True, publish_confirmed=True, disk_state="confirmed",
                input_current=True, candidates_total=2, candidates_checked=2, judged_count=2, failed_count=0,
                pending_count=0, total=0, conflicts_count=0, contradictions=[], effective_contradictions=[])


def test_no_false_green():
    assert w._audit_summary(clean(), clean())["clean_verified"]
    empty = dict(clean(), candidates_total=0, candidates_checked=0, judged_count=0)
    assert w._audit_summary(empty, empty)["clean_verified"] is False
    assert not w._audit_summary(dict(clean(), run_status="partial"), clean())["clean_verified"]
    for k, bad in dict(run_status="failed", persisted=1, publish_confirmed=False, disk_state="replaced_unverified",
                       input_current=None, candidates_total=True, judged_count=1, failed_count=False, pending_count=1,
                       conflicts_count=1, total=1, contradictions=[{}], effective_contradictions=None).items():
        assert not w._audit_summary(clean(), dict(clean(), **{k: bad}))["clean_verified"]


@pytest.fixture
def local(tmp_path, monkeypatch):
    docs = [dict(id=i, title=i, text=i, status="compiled", file_hash="secret") for i in "ABCDEFG"]
    monkeypatch.setattr(main, "_load_index", lambda: dict(documents=docs))
    monkeypatch.setattr(main, "_load_document_catalog", lambda: docs + [dict(id="Z", ingested_at="2026")])
    monkeypatch.setattr(main, "_load_ontology", lambda: dict(ontology_tree=[dict(term="港口", definition="term")],
                                                           entity_relations=[dict(source="港口", target="码头")]))
    monkeypatch.setattr(s, "load_full_text", lambda key: "正文" + key)
    monkeypatch.setattr(s, "load_summary_full", lambda key: {})
    monkeypatch.setattr(w, "load_contradictions", Mock(return_value=clean()))
    return TestClient(main.create_app(base_dir=tmp_path, allow_unmanaged=True, allow_path_override=True))


def frames(tc, query="查询", **context):
    r = tc.post(TURN, json=dict(query=query, context=context))
    assert r.status_code == 200
    events = [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")]
    assert events[0]["type"] == "meta" and events[0]["protocol"] == "workspace_stream_v1"
    assert events[-1] == dict(type="done", completed=True), events
    assert events[1]["type"] == "route" and events[-2]["type"] == "source"
    return events


def test_v1_overview_one_observation(local, monkeypatch):
    monkeypatch.setattr(w, "project_active_report", Mock(side_effect=AssertionError()))
    data = local.get(OVERVIEW).json()
    assert data["total_docs"] == 8 and data["searchable_doc_count"] == 7
    assert data["write_busy"] is None and data["service_mode"] == "ready"
    assert data["audit"]["clean_verified"] and len(data["audit"]) == 17
    assert not data["recent_docs"][0]["searchable"] and len(data["recent_docs"]) == 6
    assert "secret" not in json.dumps(data)
    w.load_contradictions.assert_called_once_with()


@pytest.mark.parametrize("ctx", [
    *[dict(doc_id=i) for i in ("", "../d", "d/", "d\\", " d", "d ", "d\nb", "x"*129)],
    dict(doc_version_id="V1"), dict(compile_id="C2"), dict(doc_id="d", doc_version_id="V0"),
    dict(compare_doc_ids=["a"]*9), dict(compare_doc_ids=list("abcde")), dict(compare_doc_ids=["a/"]),
    dict(compare_versions={"d": "V1"}), dict(compare_doc_ids=["d"], compare_compile_ids={"d": "C0"}),
    dict(term="x"*121), dict(mode_hint="invalid"), dict(other="x"),
])
def test_bad_context(ctx):
    with pytest.raises(ValidationError):
        w.WorkspaceContext(**ctx)


def test_history_limits():
    rows = [dict(role="user", content="x"*600, extra="omit")]*49 + [None]
    req = w.WorkspaceTurnRequest(query=" q ", history=rows, context=dict(compare_doc_ids=list("ABAC")))
    assert req.query == "q" and req.context.compare_doc_ids == list("ABC")
    assert req.history == [dict(role="user", content="x"*500)]*8
    for body in [dict(query=" "), dict(query="x"*4001), dict(query="q", history=rows+[None]), dict(query="q", a=1)]:
        with pytest.raises(ValidationError):
            w.WorkspaceTurnRequest(**body)


@pytest.mark.parametrize("query,ctx,kind", [
    ("稽核状态", {}, "audit_status_card"),
    ("文档属性", dict(doc_id="A"), "doc_profile_card"),
    ("版本历史", dict(doc_id="A"), "doc_version_timeline"),
    ("港口的本体定义", {}, "ontology_term_card"),
    ("上下游", dict(term="港口"), "entity_subgraph"),
    ("对比要求", dict(doc_id="M", mode_hint="direct"), None),
])
def test_structured_no_model(local, query, ctx, kind):
    rows = frames(local, query, **ctx)
    assert rows[1]["level"] == "L0" and rows[-2]["evidence_status"] == "direct_tool"
    if kind:
        assert rows[2]["component"] == kind
        assert rows[2]["trust"] == ("audit_store_projection" if kind == "audit_status_card" else "v1_compat")
    else:
        assert rows[2]["type"] == "delta"
    main.get_llm_client.assert_not_called()


def test_profile_merges_reverse_edges_by_type_but_preserves_audit_edges():
    docs = {key: dict(id=key, searchable=True) for key in "AB"}
    edges = [
        dict(source="A", target="B", type="same_topic", confidence=0.7),
        dict(source="A", target="B", type="supplements", confidence=0.8),
        dict(source="B", target="A", type="same_topic", confidence=0.9),
    ]
    profile = w._profile(docs["A"], docs, dict(edges=edges))
    related, = profile["related_docs"]
    assert related["relations"] == [dict(type="same_topic", confidence=0.9),
                                    dict(type="supplements", confidence=0.8)]
    assert (related["doc_id"], related["type"], related["confidence"]) == ("B", "same_topic", 0.9)
    assert profile["relations"] == edges


def test_profile_keeps_strongest_visible_relation_even_after_caps():
    docs = {key: dict(id=key, searchable=True) for key in "AB"}
    edges = [dict(source="A", target="B", type=f"r{i}", confidence=None) for i in range(61)]
    edges.extend(dict(source="B", target="A", type="r3", confidence=c) for c in (0, None, -1))
    profile = w._profile(docs["A"], docs, dict(edges=edges))
    related, = profile["related_docs"]
    assert [r["type"] for r in related["relations"]] == [f"r{i}" for i in range(10)]
    assert related["relations"][3]["confidence"] == 0
    assert (related["type"], related["confidence"]) == ("r3", 0)
    assert profile["relations"] == edges[:60]


@pytest.fixture
def models(monkeypatch):
    layer1 = Mock(side_effect=lambda q, index, **kw: index["documents"][:3])
    layer2 = Mock(side_effect=lambda q, candidates, *a, **kw: candidates[::-1])
    answer = Mock(side_effect=lambda *a, **kw: iter(["已核对"]))
    monkeypatch.setattr(main, "layer1_filter", layer1)
    monkeypatch.setattr(main, "layer2_score", layer2)
    monkeypatch.setattr(main, "get_llm_client", Mock(return_value=object()))
    monkeypatch.setattr(s, "llm_call_text_stream", answer)
    return layer1, layer2, answer


@pytest.mark.parametrize("ids,readable,expected", [
    ("AB", "AB", ["A", "B"]), ("BAA", "A", ["A"]), ("AB", "", []), ("AZ", "A", ["A"]),
    ("AZ", "", []), ("MZ", "A", []), ("M", "M", []),
])
def test_explicit_no_substitution(local, models, monkeypatch, ids, readable, expected):
    monkeypatch.setattr(s, "load_full_text", lambda key: key if key in readable else "")
    build = Mock(wraps=s._build_layer3_context_detailed)
    monkeypatch.setattr(s, "_build_layer3_context_detailed", build)
    rows = frames(local, compare_doc_ids=list(ids), doc_id="C", compare_versions={ids[0]: "V2"},
                  compare_compile_ids={ids[0]: "C3"})
    assert [r["doc_id"] for r in rows[-2]["sources"]] == expected
    assert rows[1]["resolved_context"]["has_explicit_compare"]
    assert not models[0].called and not models[1].called and build.call_count <= 1
    assert models[2].call_count == int(bool(expected))
    matrices = [r["data"] for r in rows if r.get("component") == "doc_comparison_matrix"]
    if expected:
        assert models[2].call_args.kwargs["retry_after_first_token"] is False
        assert {n["code"] for n in rows[1]["notices"]} >= {"version_changed", "compile_changed"}
    if rows[1]["level"] == "L2" and expected:
        matrix, = matrices
        assert [r["doc_id"] for r in matrix["included_refs"]] == expected
        assert matrix["analysis_mode"] == ("full_comparison" if len(expected) == 2 else "metadata_only_single_evidence")
    else:
        assert not matrices
    if not expected:
        assert rows[-2]["evidence_status"] == "no_candidates"


@pytest.mark.parametrize("query,doc_id,expected", [
    pytest.param("帮我对比这份方案里的本体概念和 5G 指标", "G", ("L1", None, True), id="01-focused"),
    pytest.param("帮我对比这份方案里的本体概念和 5G 指标", None, ("L1", None, False), id="01-unfocused"),
    pytest.param("对比甲乙两篇方案的 5G 性能指标", None, ("L2", None, False), id="02"),
    pytest.param("这份方案的版本历史", "G", ("L0", "doc_version_timeline", False), id="03"),
    pytest.param("当前一致性稽核完成了吗", None, ("L0", "audit_status_card", False), id="04"),
    pytest.param("为什么两篇方案的安全要求不一致", None, ("L2", None, False), id="05"),
    pytest.param("解释本体中的岸桥概念在本文档中的实际应用", "G", ("L1", None, True), id="06-focused"),
    pytest.param("解释本体中的岸桥概念在本文档中的实际应用", None, ("L1", None, False), id="06-unfocused"),
    pytest.param("查看岸桥的上下游关联实体", None, ("L0", "entity_subgraph", False), id="07"),
])
def test_historical_route(query, doc_id, expected):
    req = w.WorkspaceTurnRequest(query=query, context=dict(doc_id=doc_id))
    resolved, notices = w._resolve(req.context, {"G": {"searchable": True}})
    assert w._route(req, resolved, notices) == expected


def test_historical_route_08_deleted_direct(local, monkeypatch):
    # Deleted documents are absent from the public catalog.
    score, answer = Mock(), Mock()
    monkeypatch.setattr(s, "llm_call_json", score)
    monkeypatch.setattr(s, "llm_call_text_stream", answer)
    rows = frames(local, "查看文档属性", mode_hint="direct", doc_id="deleted")
    assert rows[1]["level"] == "L0" and rows[1]["resolved_context"]["doc_id"] is None
    assert {"code": "doc_missing", "doc_id": "deleted"} in rows[1]["notices"]
    assert rows[-2] == dict(type="source", evidence_status="direct_tool", sources=[])
    main.get_llm_client.assert_not_called()
    assert (s._CANONICAL_EMBEDDING_CLIENT.get_embedding.call_count, score.call_count, answer.call_count) == (0, 0, 0)


@pytest.mark.parametrize("q,context,level", [
    ("稽核", dict(mode_hint="qa"), "L1"),
    ("比较两篇文件", dict(mode_hint="qa"), "L1"),
    ("正文规定", dict(mode_hint="compare", compare_doc_ids=[]), "L2"),
    ("对比正文要求", dict(doc_id="G"), "L1"),
    ("对比这份方案里的正文要求", dict(doc_id="G"), "L1"),
    ("比较这篇文档的本体概念与工艺指标", dict(doc_id="G"), "L1"),
    ("比较该文档里的材料成本与施工成本", dict(doc_id="G"), "L1"),
    ("比较本文档中《甲方案》和《乙方案》的术语", dict(doc_id="G"), "L2"),
    ("比较本方案里的文档A与文档B", dict(doc_id="G"), "L2"),
    ("对比本方案与《技术规范》的正文要求", dict(doc_id="G"), "L2"),
    ("这份方案里有哪些指标和其他几篇方案冲突", dict(doc_id="G"), "L2"),
    ("多份文档是否互相矛盾", {}, "L2"),
    ("各篇方案的性能指标有何差别", {}, "L2"),
    ("解释本方案中的术语应用场景", dict(doc_id="G"), "L1"),
    ("分析文档中的稽核要求", dict(doc_id="G"), "L1"),
    ("本文对版本管理有什么规定", dict(doc_id="G"), "L1"),
    ("如何开展一致性检查", {}, "L1"),
    ("普通提问", {}, "L1"),
])
def test_route_priority_focus(local, models, q, context, level):
    rows = frames(local, q, **context)
    single = level == "L1" and bool(context.get("doc_id"))
    assert rows[1]["level"] == level and rows[1]["single_doc_focus"] is single
    assert tuple(m.call_count for m in models) == ((0, 0, 1) if single else (1, 1, 1))
    if context.get("doc_id"):
        assert rows[-2]["sources"][0]["doc_id"] == "G"


def test_single_focus_only_sends_selected_document_to_layer3(local, models, monkeypatch):
    build = Mock(wraps=s._build_layer3_context_detailed)
    answer = Mock(wraps=s.layer3_answer_stream)
    monkeypatch.setattr(s, "_build_layer3_context_detailed", build)
    monkeypatch.setattr(main, "layer3_answer_stream", answer)
    rows = frames(local, "对比这份方案里的正文要求", doc_id="G")
    assert rows[1]["single_doc_focus"] is True
    assert [r["doc_id"] for r in rows[-2]["sources"]] == ["G"]
    assert tuple(m.call_count for m in models) == (0, 0, 1)
    assert build.call_count == answer.call_count == 1
    for docs in (build.call_args.args[1], build.call_args.args[2]["documents"],
                 answer.call_args.args[1], answer.call_args.args[4]["documents"],
                 answer.call_args.kwargs["prepared_context"][2]):
        assert [d["id"] for d in docs] == ["G"]


@pytest.mark.parametrize("context", [{}, dict(doc_id="G", mode_hint="qa")])
def test_clear_focus_or_use_qa_restores_library_search(local, models, context):
    rows = frames(local, "总结正文", **context)
    assert rows[1]["level"] == "L1" and rows[1]["single_doc_focus"] is False
    assert tuple(m.call_count for m in models) == (1, 1, 1)
    assert [r["doc_id"] for r in rows[-2]["sources"]] == ["C", "B", "A"]


def test_focus_body_preflight(local, models, monkeypatch):
    monkeypatch.setattr(s, "load_full_text", lambda key: "   ")
    rows = frames(local, "总结正文", doc_id="A")
    assert rows[1]["single_doc_focus"] is True
    assert rows[-2] == dict(type="source", evidence_status="no_candidates", sources=[])
    assert rows[1]["notices"] == [dict(code="focus_doc_body_unavailable", doc_id="A")]
    assert tuple(m.call_count for m in models) == (0, 0, 0)
    main.get_llm_client.assert_not_called()


def test_components_caps_inference():
    graph = w._subgraph("a", [dict(source="a", target=f"b{i:02}", doc_id="A") for i in reversed(range(50))]
                        + [dict(source="a", target="b01")]*30)
    assert len(graph["neighbors"]) == 40 and graph["total_neighbors"] == 50
    assert len(graph["edges"]) == 60 and graph["total_edges"] == 80
    assert all(e["target"] in graph["neighbors"] for e in graph["edges"])
    assert w._component("entity_subgraph", graph, snapshot())["trust"] == "inferred_relation"
    assert w._component("entity_subgraph", graph, None)["trust"] == "v1_compat"


def test_preheader_corruption_and_v2_audit(library, monkeypatch):
    tc, _, base = library
    report = dict(clean(), run_status="partial")
    seen = []

    def project(value, path):
        assert value is report and active_snapshot().base == path
        seen.append(path)
        return clean()

    monkeypatch.setattr(w, "load_contradictions", Mock(return_value=report))
    monkeypatch.setattr(w, "project_active_report", project)
    data = tc.get(OVERVIEW).json()
    assert data["generation_id"] == "G1" and not data["audit"]["clean_verified"] and len(seen) == 1
    assert "file_hash" not in json.dumps(data) and "library_id" not in json.dumps(data)
    versions = frames(tc, "版本", doc_id="a")[2]["data"]["versions"]
    assert versions[0]["doc_version_id"] == "V1" and "file_hash" not in versions[0]
    (base / PUB / "versions/a/V1/raw.txt").write_bytes(b"bad")
    r = tc.post(TURN, json=dict(query="q"))
    assert r.status_code == 503 and r.json() == main.RECOVERY_REQUIRED_BODY
    assert tc.get(OVERVIEW).status_code == 503


@pytest.mark.parametrize("kind", ["snapshot_corrupt", "publish_corrupt", "timeout", "quota", "cancel"])
def test_stream_gate_even_after_disconnect(library, monkeypatch, kind):
    tc, _, _ = library
    failure = Mock(wraps=main._stream_failure)
    monkeypatch.setattr(main, "_stream_failure", failure)

    def layer1(*args, cancel_event, **kw):
        assert active_snapshot().row["generation_id"] == "G1"
        if kind == "timeout":
            raise TimeoutError("secret")
        if kind == "quota":
            raise RuntimeError("insufficient_quota")
        if kind != "publish_corrupt":
            cancel_event.set()
        if kind == "cancel":
            raise w.WorkspaceCancelled()
        raise PublishError(kind)

    monkeypatch.setattr(main, "layer1_filter", layer1)
    r = tc.post(TURN, json={"query": "q"})
    assert r.status_code == 200 and "secret" not in r.text
    kinds = [json.loads(line[5:])["type"] for line in r.text.splitlines() if line.startswith("data:")]
    if kind in ("snapshot_corrupt", "cancel"):
        assert kinds == ["meta"]
    else:
        assert kinds == ["meta", "error", "done"]
    assert failure.call_count == int(kind != "cancel")
    assert tc.get("/api/v1/ready").status_code == (503 if "corrupt" in kind else 200)


def test_exit_sentinel_and_full_queue(monkeypatch):
    class BadClose:
        def __iter__(self):
            return iter(())

        def close(self):
            raise RuntimeError()

    monkeypatch.setattr(w, "_turn_events", lambda *a: BadClose())
    q, stop = queue.Queue(2), threading.Event()
    w._worker(None, None, None, None, q, stop)
    assert q.get_nowait()[0] == "done" and q.get_nowait()[0] is w._WORKER_EXIT
    q.put(1)
    q.put(2)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(w._put_cancel_safe, q, 3, stop)
        stop.set()
        assert task.result(timeout=1) is False
    assert asyncio.run(asyncio.to_thread(w._queue_get_poll, q, .1)) == 1


def test_cleanup_cannot_hide_concurrent_corruption(library, monkeypatch):
    tc, _, _ = library

    class BrokenAnswer:
        def __init__(self, *args, **kwargs):
            self.event = kwargs["cancel_event"]

        def __iter__(self):
            self.event.set()
            raise PublishError("snapshot_corrupt")

        def close(self):
            raise RuntimeError("bad close")

    monkeypatch.setattr(main, "get_llm_client", lambda: object())
    monkeypatch.setattr(main, "layer3_answer_stream", BrokenAnswer)
    result = tc.post(TURN, json=dict(query="比较", context=dict(compare_doc_ids=["a", "b"])))
    assert result.status_code == 200 and '"source"' not in result.text and '"done"' not in result.text
    assert tc.get("/api/v1/ready").status_code == 503


def test_request_bound_prepared_context_and_matrix(local, models, monkeypatch):
    captured = []
    original = s._build_layer3_context_detailed

    def prepare(*args, **kw):
        captured.append(original(*args, **kw))
        return captured[-1]

    answer = Mock(wraps=s.layer3_answer_stream)
    monkeypatch.setattr(s, "_build_layer3_context_detailed", prepare)
    monkeypatch.setattr(main, "layer3_answer_stream", answer)
    rows = frames(local, "比较", compare_doc_ids=["D", "C", "B", "A"])
    assert len(captured) == 1 and answer.call_args.kwargs["prepared_context"] is captured[0]
    assert answer.call_args.kwargs["include_sources"] is False
    assert answer.call_args.kwargs["suppress_empty_sources"] is True
    assert [d["doc_id"] for d in rows[-2]["sources"]] == ["D", "C", "B", "A"]


def test_cancel_after_create_and_query_embedding(monkeypatch):
    stop, c = threading.Event(), Mock()
    c.chat.completions.create.side_effect = lambda **kw: stop.set()
    with pytest.raises(s.WorkspaceCancelled):
        list(s.llm_call_text_stream(c, "", "", "", cancel_event=stop))
    stop.clear()
    with pytest.raises(s.WorkspaceCancelled):
        s.llm_call_json(c, "", "", "", cancel_event=stop)
    stop.clear()
    c.get_embedding.side_effect = lambda text: stop.set() or [1]
    with pytest.raises(s.WorkspaceCancelled):
        s.VectorEngine(DOCS, c).search("q", cancel_event=stop)
    c.get_embedding.assert_called_once_with("q")


def test_no_retry_after_quota(monkeypatch):
    monkeypatch.setattr(s, "is_quota_error", lambda e: True)
    client = Mock()
    client.chat.completions.create.side_effect = RuntimeError("quota")
    with pytest.raises(RuntimeError, match="quota"):
        list(s.llm_call_text_stream(client, "", "", ""))
    assert client.chat.completions.create.call_count == 1


def test_v2_context_immutable_and_model_identity(library, monkeypatch):
    tc, _, _ = library
    monkeypatch.setattr(main, "get_llm_client", lambda: object())
    observed = []

    def emit(*args, **kwargs):
        observed.append(active_snapshot().row["generation_id"])
        yield "证据不足"

    monkeypatch.setattr(s, "llm_call_text_stream", emit)
    rows = frames(tc, "比较", compare_doc_ids=["a", "b"], compare_versions={"a": "V3"},
                  compare_compile_ids={"a": "C3"})
    assert observed == ["G1"]
    assert rows[1]["resolved_context"]["explicit_compare_valid_ids"] == ["a"]
    assert rows[-2]["sources"][0]["doc_version_id"] == "V1"
    assert rows[-2]["sources"][0]["compile_id"] == "C1"
