"""RF-03F: synthetic documents, in-process HTTP and offline answer streams."""
import json
from contextlib import contextmanager
from functools import partial
from unittest.mock import Mock, call, patch

import pytest
from fastapi.testclient import TestClient

from api import main, publish_store as store, publish_transactions as tx
from api.publish_binding import PublishError
from api.publish_reader import PublishedSnapshot, PublishedSnapshotReader, active_snapshot, bind_snapshot
from scripts import logger, search
from test_publish_new_version_and_dual_state import API, client
from test_publish_store_and_allocations import legacy, put


DOCS = [{"id": "b", "title": "岸桥远控方案"}, {"id": "1", "title": "蓝鲸门机智能巡检协议"}]
REFUSAL = "现有文档中未找到充分信息"
CITED = "每周需要检查两次[1]。"
REFS = "📎 **引用来源:**"
CANDIDATES = "🔎 **检索候选（未支持上述问题，仅供参考）:**"
FOOTER = "\n\n---\n" + REFS + "\n- [b] 《岸桥远控方案》"
ROUTES = ["search/stream", "qa"]


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    for module in (search, main):
        for key, name in (("BASE_DIR", "."), ("INDEX_FILE", "wiki/index.yaml"),
                          ("WIKI_DIR", "wiki"), ("RAW_DIR", "raw")):
            monkeypatch.setattr(module, key, tmp_path / name)
        monkeypatch.setattr(module, "layer1_filter", lambda q, index, **kw: index["documents"])
        monkeypatch.setattr(module, "layer2_score", lambda q, docs, *a, **kw: docs)
        monkeypatch.setattr(module, "_load_ontology", lambda: {})
    monkeypatch.setattr(main, "get_llm_client", Mock(return_value=object()))
    monkeypatch.setattr(search, "llm_call_text_stream", Mock(return_value=[CITED]))
    monkeypatch.setattr(logger, "global_logger", logger.ActivityLogger(tmp_path / "wiki"))


def request(tc, route):
    if route == "search/stream":
        return tc.get(API + route, params={"q": "q"})
    return tc.post(API + route, json={"query": "q"})


def events(tc, route):
    response = request(tc, route)
    assert response.status_code == 200
    payloads = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    end = '[DONE]' if route == "search/stream" else '{"type": "done"}'
    assert payloads[-1] == end and payloads.count(end) == 1
    return [json.loads(line) for line in payloads[:-1]]


def text(rows):
    return "".join(r.get("delta", r.get("text", "")) for r in rows)


def memory_snapshot(base, names="a"):
    docs = [dict(id=k, title="Title" + k) for k in names]
    states = {k: {"status": "compiled"} for k in names}
    states.update(raw={"status": "raw"}, error={"status": "error"}, gone={"status": "deleted"})
    return PublishedSnapshot(
        base=base, row={"library_id": "test", "generation_id": "G1", "generation_sha256": "a" * 64},
        generation={"documents": states}, index={"documents": docs}, ontology={}, kg={}, entity={},
        metadata={}, texts={k: (base / f"raw/{k}.txt").read_text() for k in names},
        summaries={k: {} for k in names}, write_busy=False, history_rows=(), history_views=(),
        active_job=None, latest_jobs_by_doc={}, recent_unpublished_jobs=[],
    )


@contextmanager
def stream_client(base, mode, names="a"):
    """Exercise HTTP with both real on-disk libraries and independent in-memory reader fixtures."""
    if mode == "memory":
        snap = memory_snapshot(base, names)
        tc = client(base)
        tc.app.state.runtime = main.AppRuntime(main.load_compile_runtime_config(base),
                                               main.ServiceReadiness(), None, base)
        with patch.object(main, "evaluate_library_mode", return_value="v2_active"), \
                patch.object(PublishedSnapshotReader, "load", return_value=snap):
            yield tc
        tc.close()
    else:
        if mode == "v2":
            tx.bootstrap(base, seed_mode="empty")
        with client(base) as tc:
            yield tc


def test_prompt_citations_and_numeric_ids(monkeypatch):
    assert all(s in search.ANSWER_SYSTEM for s in (
        "[文档标题 · 章节名]", "严禁", "📎 来源", "引用来源", "文档 ID", REFUSAL, "开头"))
    assert search._format_source_lines(DOCS) == ["- [b] 《岸桥远控方案》", "- `1` 《蓝鲸门机智能巡检协议》"]
    monkeypatch.setattr(search, "load_full_text", lambda _: "正文")
    monkeypatch.setattr(search, "load_summary_full", lambda _: {})
    prompt, footer, docs = search._build_layer3_context_detailed("q", DOCS, {})
    assert "【文档: 岸桥远控方案】\n\n\n正文" in prompt and docs == DOCS
    assert "[1]" not in footer and "`1`" in footer
    assert search.strip_system_source_footer("正文" + footer) == "正文"


@pytest.mark.parametrize("header", [REFS, CANDIDATES])
def test_only_exact_terminal_footer_is_removed(header):
    suffix = FOOTER.replace(REFS, header) + "\n- `1` 《标题》\n"
    body = "正文" + suffix + "以下仍是正文。"
    assert search.strip_system_source_footer(body) == body
    assert search.strip_system_source_footer(body + suffix) == body
    for extra in ("不是来源", "\n- 非法尾行", "。"):
        assert search.strip_system_source_footer(suffix + extra) == suffix + extra


@pytest.mark.parametrize("ref,valid", [
    ("[1]", True), ("[2]", True), ("[0]", False), ("[01]", False), ("[99]", False),
    ("[岸桥远控方案 · 第1节]", True), ("[ 岸桥远控方案·章节 ]", True),
    ("[b · 章节]", False), ("[岸桥远控方案 ·  ]", False), ("[Title · 1]", False),
    ("[title · 1]", True), ("[fallback · 1]", True), ("[b]", False),
])
def test_inline_reference_is_bound_to_injected_docs(ref, valid):
    docs = DOCS + [{"id": "C", "title": "title"}, {"id": "fallback"}]
    assert bool(search._extract_valid_inline_citations(ref, docs)) is valid


@pytest.mark.parametrize("pointer", [
    "参考资料如下[1]。", "详见文档[1]。", "具体内容请查阅[1]。", "《岸桥远控方案》[1]。",
    "[1]。", "请参阅《岸桥远控方案》[1]。", "仅供参考[1]。", "参考文档如下：\n- [1]\n- [2]",
    "《蓝鲸门机智能巡检协议》[蓝鲸门机智能巡检协议 · 例行复核]。",
])
def test_pointer_alone_or_with_refusal_is_not_evidence(pointer):
    for prefix in ("", REFUSAL + "。"):
        assert search.classify_answer_evidence(prefix + pointer, DOCS) == "insufficient_evidence"


@pytest.mark.parametrize("body", [
    "抱歉。现有文档中未找到充分信息，资料[1]仅供参考。",
    "**现有文档中未找到充分信息**。涉及的方案主要讨论吊具安全[1]。",
    "没有找到相关信息。所提供的材料不足以回答该问题[1]。",
    "提供的文档中未包含该内容。每周需要检查两次[99]。",
    "参考文档中未提及。每周需要检查两次[岸桥远控方案 ·  ]。",
    "未找到相关依据。每周需要检查两次[b · 例行复核]。",
    "现有文档中无相关信息。14 天[蓝鲸门机智能巡检协议 · 例行复核]。",
    "开头" * 126 + REFUSAL,
])
def test_refusal_cannot_be_rescued_by_disclaimer_or_invalid_reference(body):
    assert search.classify_answer_evidence(body, DOCS) == "insufficient_evidence"


@pytest.mark.parametrize("body", [
    "。", "这是流式答案。", "offline [doc_fake]", "14 天[蓝鲸门机智能巡检协议 · 例行复核]。",
    REFUSAL + "。" + CITED, CITED + REFUSAL + "。", "未找到相关信息；吊具复核周期为14天[蓝鲸门机智能巡检协议 · 例行复核]。",
    "正常回答" * 80 + REFUSAL, "参考资料如下[1]。\n另有明确结论。",
])
def test_brief_or_mixed_answers_are_not_refusals(body):
    assert search.classify_answer_evidence(body, DOCS) == "supported"


def test_first_token_precedes_final_status_and_error_propagates(monkeypatch):
    status = {}

    def broken(*a, **kw):
        yield "first"
        raise RuntimeError("private")

    monkeypatch.setattr(search, "llm_call_text_stream", broken)
    stream = search.layer3_answer_stream("q", DOCS, None, "m", {},
        prepared_context=("prompt", "", DOCS), status_out=status)
    assert next(stream) == "first" and not status
    with pytest.raises(RuntimeError):
        next(stream)
    assert status["evidence_status"] == "error"


@pytest.mark.parametrize("body,header,status", [
    ("", REFS, "empty_response"), (REFUSAL, CANDIDATES, "insufficient_evidence"),
    (CITED, REFS, "supported"),
])
def test_layer3_hint_and_optional_footer(monkeypatch, body, header, status):
    monkeypatch.setattr(search, "_build_contradiction_hint", lambda *a: "冲突提示")
    search.llm_call_text_stream.return_value = [body]
    result = {}
    kwargs = dict(prepared_context=("prompt", "", DOCS), status_out=result)
    answer = search.layer3_answer("q", DOCS, None, "m", {}, **kwargs)
    assert header in answer and ("冲突提示" in answer) == (status == "supported")
    assert result == {"evidence_status": status, "used_docs": DOCS}
    assert header not in "".join(search.layer3_answer_stream(
        "q", DOCS, None, "m", {}, include_sources=False, **kwargs))


@pytest.mark.parametrize("case", ["missing", "empty", "no_candidates", "empty_snapshot"])
def test_early_returns_never_leave_stale_evidence(tmp_path, monkeypatch, case):
    if case == "empty":
        put(search.INDEX_FILE, {"documents": []})
    if case == "no_candidates":
        legacy(tmp_path)
        monkeypatch.setattr(search, "layer1_filter", lambda *a, **kw: [])
    if case == "empty_snapshot":
        legacy(tmp_path, ["raw"])
        tx.bootstrap(tmp_path, seed_mode="empty")
    status = {"evidence_status": "supported", "used_docs": DOCS}
    assert "⚠" in search.search("q", None, False, evidence_status_out=status)
    assert status == {"evidence_status": "no_candidates", "used_docs": []}
    search.llm_call_text_stream.assert_not_called()


def test_standalone_snapshot_forwards_outputs_and_suppresses_empty(tmp_path):
    legacy(tmp_path)
    tx.bootstrap(tmp_path, seed_mode="empty")
    search.llm_call_text_stream.return_value = []
    used, status = [], {}
    assert active_snapshot() is None
    assert search.search("q", None, False, used_docs_out=used, evidence_status_out=status,
                         suppress_empty_sources=True) == ""
    assert status == {"evidence_status": "empty_response", "used_docs": used}
    assert [d["id"] for d in used] == ["a"] and active_snapshot() is None


@pytest.mark.parametrize("mode", ["v1", "v2", "memory"])
@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize("route", ["search", *ROUTES])
def test_one_context_per_request(tmp_path, monkeypatch, mode, fallback, route):
    legacy(tmp_path, ["compiled"] * 2)
    (tmp_path / "raw/a.txt").write_bytes(b" ")
    if fallback:
        for module in (main, search):
            monkeypatch.setattr(module, "layer2_score", Mock(return_value=[]))
    with stream_client(tmp_path, mode, "ab") as tc, \
            patch.object(search, "load_full_text", wraps=search.load_full_text) as body, \
            patch.object(search, "load_summary_full", wraps=search.load_summary_full) as summary, \
            patch.object(search, "_build_layer3_context_detailed", wraps=search._build_layer3_context_detailed) as build:
        if route == "search":
            data = request(tc, route).json()
            assert data["evidence_status"] == "supported"
            assert "Used docs: b" in (tmp_path / "wiki/log.md").read_text(encoding="utf8")
            sources = data["sources"]
        else:
            rows = events(tc, route)
            frame = next(r for r in rows if r.get("type") == "source")
            sources = frame["citations" if route == "qa" else "sources"]
    assert [s["doc_id"] for s in sources] == ["b"]
    assert build.call_count == 1 and build.call_args.kwargs["require_nonempty_text"]
    assert body.call_args_list == summary.call_args_list == [call("a"), call("b")]
    assert "original-b" in search.llm_call_text_stream.call_args.args[3]


def test_unreadable_document_skipped_only_in_v1(tmp_path, monkeypatch):
    legacy(tmp_path, ["compiled"] * 2)
    monkeypatch.setattr(search, "load_full_text", Mock(side_effect=[OSError(), "text", OSError()]))
    used = []
    search.search("q", None, False, used_docs_out=used)
    assert [d["id"] for d in used] == ["b"]
    with bind_snapshot(object()), pytest.raises(PublishError, match="snapshot_corrupt"):
        search._build_layer3_context_detailed("q", DOCS, {}, require_nonempty_text=True)


def wrap_stream(kind):
    native = search.layer3_answer_stream
    if kind == "native":
        return native
    if kind == "partial":
        return partial(native, include_sources=True)
    if kind == "mock":
        return Mock(wraps=native)
    if kind == "prepared":
        def prepared(*args, contradictions, prepared_context, history=None):
            return native(*args, contradictions=contradictions, history=history, prepared_context=prepared_context)
        return prepared
    if kind == "status":
        def status(*args, contradictions, history=None, status_out=None):
            return native(*args, contradictions=contradictions, history=history, status_out=status_out)
        return status

    def legacy_stream(*args, contradictions, history=None):
        return native(*args, contradictions=contradictions, history=history)
    return legacy_stream


@pytest.mark.parametrize("kind", ["native", "partial", "mock", "prepared", "status", "legacy"])
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("body,status", [
    ("", "empty_response"), (" \n ", "empty_response"), (REFUSAL, "insufficient_evidence"),
    (CITED, "supported"), ("中间示例" + FOOTER + "\n仍有回答。", "supported"),
])
def test_capability_matrix(tmp_path, monkeypatch, kind, route, body, status):
    legacy(tmp_path, ["compiled"])
    monkeypatch.setattr(main, "layer3_answer_stream", wrap_stream(kind))
    search.llm_call_text_stream.return_value = [body]
    rows = events(TestClient(main.create_app(allow_unmanaged=True)), route)
    assert not any(r.get("type") == "error" for r in rows)
    assert text(rows).startswith(body)
    frames = [r for r in rows if r.get("type") == "source"]
    if route == "qa":
        assert frames[0]["citations"][0]["doc_id"] == "a"
        if status == "supported":
            assert len(frames) == 1
        else:
            assert rows[-2:] == [{"type": "source", "citations": []}, {"type": "entity", "ids": []}]
    else:
        assert rows[0]["protocol"] == "search_stream_v2" and rows[0]["step"] == 1
        expected = [] if status == "empty_response" else [{"doc_id": "a", "title": "Titlea"}]
        assert frames == [{"type": "source", "evidence_status": status, "sources": expected}]
        assert rows.index(frames[0]) > next(i for i, r in enumerate(rows) if r.get("step") == 3)
        compatibility = [r for r in rows if r.get("section") == "sources"]
        assert len(compatibility) == int(kind in ("native", "partial") and status != "empty_response")
    if kind in ("native", "partial") and status == "empty_response":
        assert text(rows) == body
    elif status != "empty_response":
        assert text(rows)[len(body):].count("Titlea") == 1
        if status == "insufficient_evidence":
            assert "检索候选" in text(rows)
    search.llm_call_text_stream.assert_called_once()


def test_explicit_capabilities_exclude_positional_only_and_var_kwargs():
    def wrapper(first, /, second=None, *, third=None, **rest):
        pass
    optional = dict(first=1, second=2, third=3, other=4)
    assert main._filter_optional_kwargs(wrapper, search.search, optional) == dict(second=2, third=3)
    assert not main._accepts_explicit_kwarg(Mock(), "status_out")
    assert not main._accepts_explicit_kwarg(object(), "other")


@pytest.mark.parametrize("body,status", [
    ("", "empty_response"), ("  ", "empty_response"), (REFUSAL, "insufficient_evidence"),
    ("offline [doc_fake]", "supported"), (None, "no_candidates"),
])
def test_sync_does_not_promote_body_ids(tmp_path, monkeypatch, body, status):
    legacy(tmp_path)
    search.llm_call_text_stream.return_value = [body]
    if body is None:
        (tmp_path / "raw/a.txt").write_bytes(b"")
    monkeypatch.setattr(main, "_load_index", Mock(side_effect=AssertionError("regex fallback")))
    data = request(TestClient(main.create_app(allow_unmanaged=True)), "search").json()
    assert data["evidence_status"] == status
    if status in ("empty_response", "no_candidates"):
        assert data["sources"] == [] and REFS not in data["answer"]
    if status == "supported":
        assert data["sources"] == [{"doc_id": "a", "title": "Titlea"}]
    if status == "insufficient_evidence":
        assert CANDIDATES in data["answer"] and REFS not in data["answer"]
    if body is None:
        search.llm_call_text_stream.assert_not_called()
        assert "Used docs:" in (tmp_path / "wiki/log.md").read_text(encoding="utf8")


def test_sync_wrapper_supports_outputs_but_not_suppression(monkeypatch):
    def wrapped(q, client, verbose, *, used_docs_out, evidence_status_out):
        evidence_status_out.update(evidence_status="no_candidates", used_docs=[])
        return "没有候选 [doc_forged]"

    monkeypatch.setattr(main, "search", wrapped)
    data = request(TestClient(main.create_app(allow_unmanaged=True)), "search").json()
    assert data["evidence_status"] == "no_candidates" and data["sources"] == []


@pytest.mark.parametrize("route", ROUTES)
def test_snapshot_corruption_before_response(tmp_path, route):
    tx.bootstrap(legacy(tmp_path), seed_mode="empty")
    with client(tmp_path) as tc:
        (tmp_path / store.PUB / "versions/a/V1/raw.txt").write_bytes(b"private")
        response = request(tc, route)
        assert response.status_code == 503 and response.json() == main.RECOVERY_REQUIRED_BODY


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mode", ["v2", "memory"])
@pytest.mark.parametrize("stage", ["get_llm_client", "_load_index", "_load_ontology",
                                   "quota", "timeout", "model", "snapshot"])
def test_stream_error_scope(tmp_path, monkeypatch, route, mode, stage):
    legacy(tmp_path)
    error = RuntimeError("private")
    if stage == "snapshot":
        error = PublishError("snapshot_corrupt")
    if stage == "quota":
        error.status_code = 402
    if stage == "timeout":
        error = TimeoutError("private")
    if stage in ("get_llm_client", "_load_index", "_load_ontology"):
        monkeypatch.setattr(main, stage, Mock(side_effect=error))
    else:
        def fail(*args, **kwargs):
            yield "已生成"
            raise error
        monkeypatch.setattr(search, "llm_call_text_stream", fail)
    with stream_client(tmp_path, mode) as tc:
        rows = events(tc, route)
        assert ("额度" if stage == "quota" else "请稍后重试") in text(rows)
        assert "private" not in str(rows) and "snapshot_corrupt" not in str(rows)
        assert tc.get(API + "ready").status_code == (503 if stage == "snapshot" else 200)
    if route == "search/stream":
        assert rows[0]["protocol"] == "search_stream_v2" and rows[0]["type"] == "thought"
        assert rows[-2] == {"type": "error", "code": "stream_error"} and "delta" in rows[-1]
        assert not any(r.get("type") == "source" or "section" in r for r in rows)
    else:
        assert not any(r.get("citations") == [] or r.get("ids") == [] for r in rows)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mode", ["v2", "memory"])
def test_recoverable_scoring_error_keeps_service_ready(tmp_path, monkeypatch, route, mode):
    legacy(tmp_path)
    monkeypatch.setattr(main, "layer2_score", Mock(side_effect=TimeoutError("private")))
    with stream_client(tmp_path, mode) as tc:
        assert CITED in text(events(tc, route))
        assert tc.get(API + "ready").status_code == 200


def counts(data):
    return data["doc_count"], data["searchable_doc_count"], data["total_docs"]


@pytest.mark.parametrize("route", ["qa", "search/stream", "health"])
def test_reader_failure_on_first_probe(tmp_path, route):
    legacy(tmp_path)
    with stream_client(tmp_path, "memory") as tc:
        with patch.object(PublishedSnapshotReader, "load", side_effect=PublishError("snapshot_corrupt")), \
                patch.object(main, "_load_index") as index, patch.object(main, "_load_document_catalog") as catalog:
            if route == "health":
                response = tc.get(API + route)
                data = response.json()
                assert response.status_code == 200 and counts(data) == (0, 0, 0)
                assert not data["ready"] and data["service_mode"] == "recovery_required"
            else:
                response = request(tc, route)
                assert response.status_code == 503 and response.json() == main.RECOVERY_REQUIRED_BODY
            catalog.assert_not_called()
            index.assert_not_called()
            main.get_llm_client.assert_not_called()
        assert tc.get(API + "ready").status_code == 503


def test_memory_snapshot_health_and_standalone_recursion(tmp_path):
    legacy(tmp_path)
    with stream_client(tmp_path, "memory") as tc, patch.object(PublishedSnapshot, "catalog") as catalog:
        assert counts(tc.get(API + "health").json()) == (1, 1, 3)
        catalog.assert_not_called()
    used, status = [], {}
    with patch.object(search, "snapshot_for", return_value=memory_snapshot(tmp_path)):
        search.llm_call_text_stream.return_value = []
        assert search.search("q", None, False, used_docs_out=used, evidence_status_out=status,
                             suppress_empty_sources=True) == ""
    assert status == {"evidence_status": "empty_response", "used_docs": used}
    assert [d["id"] for d in used] == ["a"] and active_snapshot() is None
    with bind_snapshot(memory_snapshot(tmp_path, "")):
        search.search("q", None, False, used_docs_out=used, evidence_status_out=status)
    assert status == {"evidence_status": "no_candidates", "used_docs": []} and not used


def test_first_health_probe_reports_corruption_and_v2_never_scans_catalog(tmp_path, monkeypatch):
    tx.bootstrap(legacy(tmp_path), seed_mode="empty")
    catalog = Mock(side_effect=AssertionError("catalog scan"))
    monkeypatch.setattr(PublishedSnapshot, "catalog", catalog)
    monkeypatch.setattr(main, "_load_document_catalog", catalog)
    monkeypatch.setattr(main, "_load_index", catalog)
    with client(tmp_path) as tc:
        assert counts(tc.get(API + "health").json()) == (1, 1, 3)
        assert tc.delete(API + "docs/b").status_code == 200
        assert counts(tc.get(API + "health").json()) == (1, 1, 2)
        (tmp_path / store.PUB / "versions/a/V1/raw.txt").write_bytes(b"private")
        response = tc.get(API + "health")
        data = response.json()
        assert response.status_code == 200 and counts(data) == (0, 0, 0)
        assert not data["ready"] and data["service_mode"] == "recovery_required"
        assert "private" not in response.text and str(tmp_path) not in response.text
    catalog.assert_not_called()


def test_health_v1_catalog_failure_unmanaged_and_gate(tmp_path, monkeypatch):
    legacy(tmp_path)
    catalog = Mock(wraps=main._load_document_catalog)
    monkeypatch.setattr(main, "_load_document_catalog", catalog)
    for unmanaged in (False, True):
        tc = TestClient(main.create_app(allow_unmanaged=unmanaged))
        assert counts(tc.get(API + "health").json()) == (1, 1, 1)
    catalog.assert_not_called()
    with client(tmp_path) as tc:
        assert counts(tc.get(API + "health").json()) == (1, 1, 3)
        catalog.side_effect = OSError("private")
        assert counts(tc.get(API + "health").json()) == (1, 1, 1)
        tc.app.state.runtime.readiness.mark_recovery_required("private")
        assert not tc.get(API + "health").json()["ready"]
        assert catalog.call_count == 2
