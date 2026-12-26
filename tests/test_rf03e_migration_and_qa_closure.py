"""RF-03E. Synthetic libraries, real migration and HTTP boundaries, local model doubles."""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
import yaml

from api import main, publish_store as store, publish_transactions as tx
from api.publish_binding import LOCAL, PublishError, read
from api.publish_reader import bind_snapshot
from scripts import logger, search
from test_publish_bootstrap_and_recovery import Crash, crash_after, resume
from test_publish_new_version_and_dual_state import API, client, post, version
from test_publish_store_and_allocations import legacy, put
from test_rf03d_business_closure import (
    EMPTY, GLOBAL, cli, extract, node, offline, receipt, recompile, remove, tree,
)


def roots(base, docs="abcdef"):
    legacy(base, ["compiled"] * len(docs))
    for doc in docs:
        extract(base, doc, [node("leaf" + doc, "root", grandparent="old" + doc)])
    put(base / GLOBAL, dict(ontology_tree=[node("root", definition="owned")]))
    return [dict(doc_id=d, term="leaf"+d, parent="root", declared_grandparent="old"+d,
                 authoritative_parent=None) for d in docs]


def test_six_root_hints_migration_replay_and_lifecycle(tmp_path, monkeypatch, capsys):
    base = tmp_path / "kb"
    base.mkdir()
    expected = roots(base)
    offline(base, monkeypatch, [])
    seed = tmp_path / "seed.yaml"
    diagnostic = cli(capsys, base, "check-legacy")
    assert diagnostic["superseded_grandparent_hints"] == expected
    report = cli(capsys, base, "extract-legacy-seed", "--output", seed)
    assert report["superseded_grandparent_hints"] == expected
    assert read(seed)["total_nodes"] == 1
    tx.bootstrap(base, seed_ontology=seed)
    assert resume(base) == "v2_active"
    assert tree(base)["total_nodes"] == 7
    audit = cli(capsys, base, "check-v2-compat")
    assert audit["superseded_grandparent_hint_count"] == 6
    assert audit["superseded_grandparent_docs"] == list("abcdef")
    assert audit["unverified_checks"] == [
        "library_lock_acquisition", "transaction_dir_durability_probe",
        "running_process_orphans", "deep_cleanup_target_verification"]
    with client(base) as tc:
        assert "superseded" not in tc.get(API + "ontology").text
        assert receipt(tc, post(tc, "upload", b"new"))["generation_id"] == "G2"
        assert recompile(tc)["generation_id"] == "G3"
        assert version(tc, "b", b"updated")["generation_id"] == "G4"
        assert remove(tc, "c")["generation_id"] == "G5"
    assert resume(base) == "v2_active"
    assert tree(base)["total_nodes"] == 4
    assert tree(base)["ontology_tree"][0]["definition"] == "owned"
    assert store.audit_v2_ontology_history(base)["superseded_grandparent_docs"] == list("def")
    with patch.object(store, "history_rows", wraps=store.history_rows) as history, \
            patch.object(store, "generation", wraps=store.generation) as generations, \
            patch.object(store, "verify_delta", wraps=store.verify_delta) as deltas:
        assert store.verify_static(base)["generation_id"] == "G5"
    history.assert_called_once()
    # Existing delta (G2 base) and reservation proofs (original + history) only.
    assert sum(c.args[1]["generation_id"] == "G1" for c in generations.call_args_list) == 3
    proof = deltas.call_args_list[0].kwargs["g1_objects"]
    assert proof == {f"derived/{d}/V1/C1" for d in "abcdef"}
    assert deltas.call_count == 4 and all(c.kwargs["g1_objects"] is proof for c in deltas.call_args_list)


@pytest.mark.parametrize("bad", [
    [node("child", "root", grandparent="A"), node("other", "root", grandparent="B")],
    [node("child", "root", grandparent="A"), node("root")],
    [node("child", "root", grandparent=" ")], [node("child", "root", grandparent=False)],
    [node("child", grandparent="A")],
])
def test_inventory_direct_bootstrap_rejects_before_publication(tmp_path, bad):
    legacy(tmp_path, ["compiled"])
    extract(tmp_path, "a", bad)
    seed = tmp_path / "seed.yaml"
    put(seed, dict(ontology_tree=[node("root")]))
    with pytest.raises(PublishError, match="grandparent_conflict"):
        tx.bootstrap(tmp_path, seed_ontology=seed)
    assert not (tmp_path / store.PUB).exists()


def test_seed_namespace_authority_own_parent_and_deduplication():
    rebuild = store._rebuild_ontology_from_sources
    seed = dict(ontology_tree=[node("p", False, "preserved")])
    a = node("a", "p", grandparent="old")
    b = node("b", "p", grandparent="different")
    hints = [None]
    result = rebuild(seed, [("z", [b]), ("a", [a, dict(a)]), ("seed", [])], EMPTY,
                     strict_sources={"seed"}, superseded_hints=hints)
    assert result["ontology_tree"][0]["definition"] == "preserved"
    assert [(h["doc_id"], h["term"]) for h in hints] == [("a", "a"), ("z", "b")]
    with pytest.raises(PublishError, match="invalid_ontology"):
        rebuild(seed, [], EMPTY, strict_seed=True)
    with pytest.raises(PublishError, match="invalid_ontology"):
        rebuild(EMPTY, [("seed", [node("p", False)])], EMPTY, strict_sources={"seed"})
    with pytest.raises(PublishError, match="grandparent_conflict"):
        rebuild(seed, [("seed", [a])], EMPTY, strict_sources={"seed"})
    with pytest.raises(PublishError, match="grandparent_conflict"):
        rebuild(dict(ontology_tree=[node("p"), a]), [], EMPTY)
    seed = dict(ontology_tree=[node("g"), node("p", "g")])
    good = node("ok", "p", grandparent="g")
    for rows in ([good, a], [a, good]):
        with pytest.raises(PublishError, match="grandparent_conflict"):
            rebuild(seed, [("doc", rows)], EMPTY)
    rebuild(seed, [("doc", [good, node("p", "g")])], EMPTY, superseded_hints=hints)
    assert hints == []
    rebuild(seed, [("doc", [a])], EMPTY, superseded_hints=hints)
    assert hints == [dict(doc_id="doc", term="a", parent="p", declared_grandparent="old",
                          authoritative_parent="g")]


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("damage,code", [
    ("missing", "dangling_parent"), ("definition", "conflicting_term"),
    ("identity", "invalid_ontology"), ("nodes", "invalid_ontology"), ("tree", "ontology_mismatch"),
])
def test_g1_digest_consistent_invalid_sources(tmp_path, monkeypatch, damage, code, recovery):
    base = legacy(tmp_path, ["compiled"])
    extract(base, "a", [node("p", definition="owned"), node("leaf", "p")])
    build = store.build_bootstrap

    def damaged(root, inv, *args):
        # Model an older writer. All hashes, object ownership and manifest remain consistent.
        doc = read(base / "meta/ontology/a.ontology.yaml")
        if damage == "missing":
            doc["ontology_nodes"].pop(0)
        elif damage == "definition":
            doc["ontology_nodes"].append(node("p"))
        elif damage == "identity":
            doc["doc_id"] = "other"
        elif damage == "nodes":
            doc["ontology_nodes"] = {}
        else:
            inv.generation["global_ontology.yaml"] = store.encode(dict(EMPTY, total_nodes=0))
        inv.derived["a"]["ontology.yaml"] = store.encode(doc)
        return build(root, inv, *args)

    monkeypatch.setattr(store, "build_bootstrap", damaged)
    if recovery:
        with monkeypatch.context() as mp:
            crash_after(mp, "COMMITTED")
            with pytest.raises(Crash, match="COMMITTED"):
                tx.bootstrap(base, seed_mode="empty")
        with pytest.raises(PublishError, match=code):
            resume(base)
    else:
        with pytest.raises(PublishError, match=code):
            tx.bootstrap(base, seed_mode="empty")
    assert not (base / store.PUB / "current.yaml").exists()
    assert read(base / LOCAL)["state"] == "initializing"


def test_g1_compat_no_ancestor_synthesis_and_g2_strict_provenance(tmp_path):
    root = tmp_path
    doc = dict(status="compiled", doc_version_id="V1", compile_id="C1")
    docs = {"seed": doc}
    put(root / "seeds/key.yaml", dict(ontology_tree=[node("p", False, children={})]))
    obj = "derived/seed/V1/C1"
    data = dict(doc_id="seed", ontology_nodes=[node("x", "p", grandparent="g")])
    put(root / obj / "ontology.yaml", data)
    expected = store.ontology_tree(EMPTY, [[node("p"), node("x", "p")]])
    store._verify_g1_ontology(root, "key", docs, expected)
    assert not store._g1_migrated_docs(root, docs)
    with pytest.raises(PublishError, match="grandparent_conflict"):
        store.rebuild_active_ontology(root, "key", docs, expected)
    with patch.object(store, "history_rows", side_effect=AssertionError):
        assert store._g1_migrated_docs(root, docs, g1_objects={obj}) == {"seed"}
        assert store.rebuild_active_ontology(root, "key", docs, expected, g1_objects={obj}) == expected
        for options in (dict(g1_objects={obj}, strict_docs={"seed"}), dict(g1_objects=set())):
            with pytest.raises(PublishError, match="grandparent_conflict"):
                store.rebuild_active_ontology(root, "key", docs, expected, **options)
    doc["compile_id"] = "C2"
    put(root / "derived/seed/V1/C2/ontology.yaml", data)
    with pytest.raises(PublishError, match="grandparent_conflict"):
        store.rebuild_active_ontology(root, "key", docs, expected, g1_objects={obj})
    with pytest.raises(PublishError, match="dangling_parent"):
        store._rebuild_ontology_from_sources(EMPTY, [("a", data["ontology_nodes"])], expected,
                                             allow_ancestor_materialization=False)


@pytest.mark.parametrize("rows", [
    [node("p", grandparent="g")], [node("a", "p", grandparent="g")],
    [node("p"), node("a", "p", grandparent="wrong")],
    [node("p", "g"), node("a", "p", grandparent="g"), node("b", "p", grandparent="other")],
    [node("p"), node("a", "p", grandparent=[])], [node("a", "p", grandparent=" ")],
])
def test_invalid_global_grandparents_even_unused(tmp_path, rows):
    put(tmp_path / GLOBAL, dict(ontology_tree=rows))
    with pytest.raises(PublishError, match="invalid_legacy_global_ontology"):
        store.diagnose_legacy_ontology(tmp_path)


def test_global_one_read_per_stage_same_bytes_and_no_global(tmp_path, monkeypatch):
    roots(tmp_path, "a")
    path = tmp_path / GLOBAL
    payload = path.read_bytes()
    reads = []
    original = Path.read_bytes

    def count(p):
        if p == path:
            reads.append(p)
        return original(p)

    monkeypatch.setattr(Path, "read_bytes", count)
    structure = store._collect_legacy_ontology_structure(tmp_path)
    _, _, fp, _ = store._build_minimal_legacy_seed(tmp_path, structure)
    assert fp == (True, sha256(payload).hexdigest()) and reads == [path]
    reads.clear()
    store.extract_legacy_seed(tmp_path)
    assert reads == [path, path]
    path.unlink()
    extract(tmp_path, "a", [])
    assert store.extract_legacy_seed(tmp_path)[1]["superseded_grandparent_hints"] == []


@pytest.mark.parametrize("damage,code", [
    ("yaml", "invalid_yaml"), ("root", "invalid_legacy_global_ontology"),
    *[(key, "ontology_mismatch") for key in
      ("bytes", "missing", "appeared", "grandparent", "extra", "docs", "tree", "hints")],
])
def test_extraction_rechecks_both_stages(tmp_path, monkeypatch, damage, code):
    roots(tmp_path, "a")
    path = tmp_path / GLOBAL
    if damage == "appeared":
        path.unlink()
        extract(tmp_path, "a", [])
    real = store.inventory
    build = store._build_minimal_legacy_seed

    def precheck(*args):
        result = build(*args)
        if damage == "hints":
            result[-1]["superseded_grandparent_hints"] = []
        return result

    def changed(base, seed):
        if damage in ("extra", "grandparent"):
            extract(base, "a", [dict(node("leafa", "root", grandparent="olda"), **{damage: "changed"})])
        inv = real(base, seed)
        if damage == "yaml":
            path.write_bytes(b"[")
        elif damage == "root":
            path.write_bytes(b"[]")
        elif damage == "bytes":
            path.write_bytes(path.read_bytes() + b"\n")
        elif damage == "missing":
            path.unlink()
        elif damage == "appeared":
            put(path, EMPTY)
        elif damage == "docs":
            inv.derived.clear()
        elif damage == "tree":
            inv.generation["global_ontology.yaml"] = store.encode(EMPTY)
        return inv

    monkeypatch.setattr(store, "inventory", changed)
    monkeypatch.setattr(store, "_build_minimal_legacy_seed", precheck)
    with pytest.raises(PublishError, match=code):
        store.extract_legacy_seed(tmp_path)


HISTORY = [dict(role="user", content="historic")]
QUERY = "current"
ROUTES = ["qa", "search/stream"]


@pytest.fixture(autouse=True)
def isolate_search(tmp_path, monkeypatch):
    for module in (main, search):
        for key, path in (("BASE_DIR", "."), ("RAW_DIR", "raw"), ("WIKI_DIR", "wiki"),
                          ("INDEX_FILE", "wiki/index.yaml")):
            monkeypatch.setattr(module, key, tmp_path / path)
    monkeypatch.setattr(search, "GLOBAL_ONTOLOGY_FILE", tmp_path / GLOBAL)
    monkeypatch.setattr(logger, "global_logger", logger.ActivityLogger(tmp_path / "wiki"))
    monkeypatch.setattr(main, "get_llm_client", lambda: object())
    monkeypatch.setattr(search, "llm_call_text_stream", Mock(return_value=["local-answer"]))
    monkeypatch.setattr(search, "llm_call_json", Mock(return_value={"scores": []}))
    monkeypatch.setattr("scripts.embedding_client.EmbeddingClient", Mock(side_effect=RuntimeError("offline")))
    search._layer2_cache_reset()
    yield
    search._layer2_cache_reset()


def ids(rows):
    return [doc["id"] for doc in rows]


def test_defensive_history_limits_order_and_roles(monkeypatch):
    invalid = [None, 1, {}, dict(role=[], content="poison"), dict(role="user", content=1),
               dict(role="system", content="poison"), dict(role="user", content=" ")]
    valid = [dict(role="user", content=f" item{i} ") for i in range(11)]
    turns = valid + HISTORY * 2 + [dict(role="user", content=" current "),
                                   dict(role="assistant", content="reply")] + invalid
    assert search.build_retrieval_query(" current ", turns) == "current historic item10"
    assert search.build_retrieval_query(QUERY, turns, max_turns=1, max_chars=4) == "current hist"
    for query in (" ", None, 42):
        assert search.build_retrieval_query(query, turns) == query
    for history in (None, invalid, {}, "text", tuple(valid)):
        assert search.build_retrieval_query(" q ", history) == " q "
        assert search._normalize_layer2_history(history) == ()
    assert search._normalize_layer2_history(turns, max_turns=2, max_chars=3) == (
        ("user", "cur"), ("assistant", "rep"))
    monkeypatch.setattr(search, "load_full_text", lambda _: "body")
    prompt = search._build_layer3_context_detailed(QUERY, [{"id": "a"}], {}, valid+invalid)[0]
    assert "item0" not in prompt and "item1" in prompt and "poison" not in prompt
    assert prompt.count("用户:") == 10


def test_vector_cache_including_empty_and_no_repeat(monkeypatch):
    docs = [dict(id="A", text="bodyA"), dict(id="B", text="bodyB"), dict(id="C", embedding=[1, 0])]
    client = Mock()
    client.get_embedding.side_effect = lambda t: {
        "current": [0, 1], "current historic": [1, 0], "bodyA": [], "bodyB": [1, -1],
    }[t]
    monkeypatch.setattr("scripts.embedding_client.EmbeddingClient", lambda: client)
    result = search.layer1_filter(QUERY, dict(documents=docs), history=HISTORY)
    assert ids(result) == ["C", "B"]
    assert client.get_embedding.call_args_list == [call(QUERY), call("bodyA"), call("bodyB"),
                                                   call("current historic")]


@pytest.mark.parametrize("scores,history_text,expected,calls", [
    (None, "none", [], 0), ({}, "none", [], 1), ({"a": 0.0}, "none", [], 1),
    (RuntimeError("private"), "none", [], 1), ({"a": 0.3}, "historic", ["b"], 1),
    ({"a": 0.9}, "historic", ["a", "b"], 1), ({"a": 0.9}, "none", ["a"], 1),
    ({"a": 0.3}, "none", ["b"], 2),
])
def test_vector_call_bound_and_topic_switch(monkeypatch, scores, history_text, expected, calls, caplog):
    engine = Mock()
    engine.search.side_effect = [scores, {"b": 0.9}]
    factory = Mock(return_value=engine, side_effect=RuntimeError("private") if scores is None else None)
    monkeypatch.setattr(search, "VectorEngine", factory)
    docs = [dict(id="a"), dict(id="b", text=history_text)]
    result = search.layer1_filter(QUERY, dict(documents=docs), history=HISTORY)
    assert ids(result) == expected and engine.search.call_count == calls
    factory.assert_called_once()
    assert "private" not in caplog.text


def test_vector_aux_failure_and_single_slot(monkeypatch):
    engine = Mock()
    engine.search.side_effect = [{"a": 0.1}, TimeoutError(), {"a": 0.8}]
    monkeypatch.setattr(search, "VectorEngine", lambda docs: engine)
    index = dict(documents=[dict(id="a"), dict(id="b")])
    assert search.layer1_filter(QUERY, index, history=HISTORY) == []
    index["documents"][1]["text"] = "historic"
    docs, added = search._layer1_filter_with_history_ids(QUERY, index, 1, history=HISTORY)
    assert ids(docs) == ["a"] and not added


def siblings():
    return dict(ontology_tree=[node("topic", children=[node("historic"), node("sibling")])])


def deep_candidates():
    # H is 21st on the expanded history path. C is boosted by the sibling alone.
    return [dict(id=f"p{i}", text="current " * 5 + ("sibling " * 5 if i == 2 else ""))
            for i in range(20)] + [dict(id="H", text="historic")]


def test_full_depth_then_reserve_and_original_words_first():
    docs = deep_candidates()
    ontology = siblings()
    full, added = search._layer1_filter_with_history_ids(
        QUERY, dict(documents=docs), ontology=ontology, history=HISTORY)
    assert ids(full) == ids(docs[:19]) + ["H"] and added == {"H"}
    for proof in (added, None):
        fallback = search.select_layer2_fallback(full, QUERY, HISTORY, ontology=ontology, history_doc_ids=proof)
        assert ids(fallback) == ["p0", "p1", "H"]
    # A stronger literal hit in the middle cannot displace a proven tail document.
    rival = dict(id="rival", text="historic " * 5)
    assert search.select_layer2_fallback(full[:2] + [rival] + full[2:], QUERY, HISTORY,
                                         history_doc_ids=added)[-1]["id"] == "H"
    assert search.select_layer2_fallback(full[:-1], QUERY, HISTORY, ontology=ontology) == full[:3]
    assert search.select_layer2_fallback(full, QUERY, HISTORY, limit=1) == full[:1]
    assert search.select_layer2_fallback(full, QUERY) == full[:3]
    more = [dict(id=f"h{i}", text="historic") for i in range(8)]
    for k, count in [(3, 1), (8, 2), (20, 5)]:
        ranked, tail = search._layer1_filter_with_history_ids(
            QUERY, dict(documents=docs[:k] + more), k, history=HISTORY)
        assert len(ranked) == k and tail == set(ids(more[:count]))
        assert ids(ranked)[:k-count] == ids(docs[:k-count])


def test_scoring_prompt_from_actual_client_and_history_cache(monkeypatch):
    fake = Mock()
    fake.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(content='{"scores":[{"doc_id":"a","score":0.9}]}'))]
    monkeypatch.setattr(search, "llm_call_json", REAL_JSON_CALL)
    candidates = [{"id": "a"}, dict(id="b", abstract_short=None, abstract=[], title={},
                                    ontology_terms=[1], sections=[None, {}])]
    context = [dict(role="user", content="discard")] + HISTORY * 3 + [
        dict(role="assistant", content="y"*201)]
    for h in (context, context[1:], HISTORY, None, []):
        assert search.layer2_score(QUERY, candidates, fake, "local", history=h) == candidates[:1]
    calls = fake.chat.completions.create.call_args_list
    assert len(calls) == 3
    system, user = [m["content"] for m in calls[0].kwargs["messages"]]
    assert "doc_id" in system and "标题" in system
    assert "最近对话上下文" in user and "当前查询: current" in user and "historic" in user
    assert "y"*200 in user and "y"*201 not in user and "discard" not in user
    assert "None" not in user and "doc_id: a" in user
    assert calls[-1].kwargs["messages"][1]["content"].startswith("查询: current")


REAL_JSON_CALL = search.llm_call_json


@pytest.mark.parametrize("label,expected", [
    (" X ", "X"), ("【 [X] 】", None), ("【X】", None), ("[X]", "a"),
    ("【 [Y] 】", "Y"), ("《原题》", "b"), ("原题", "b"),
    ("同名", None), ("【同名】", None), ("【 】", None), ("  ", None),
    ("【多义】", None), ("多义", "e"), ("《多义》", "f"),
    ("other", None), ([], None), (None, None),
])
def test_label_namespaces_and_nested_decoration(label, expected):
    candidates = [dict(id="X"), dict(id="Y"), dict(id="a", title="[X]"),
                  dict(id="b", title="《原题》"), dict(id="c", title="同名"),
                  dict(id="d", title="同名"), dict(id="e", title="多义"),
                  dict(id="f", title="《多义》"), dict(id="g", title="【 】")]
    search.llm_call_json.return_value = dict(scores=[dict(doc_id=label, score=0.9)])
    result = search.layer2_score(QUERY, candidates, None, "m")
    assert ids(result) == ([expected] if expected else [])
    assert bool(search._LAYER2_CACHE) == bool(expected)


@pytest.mark.parametrize("malformed", [
    None, [], {}, {"scores": {}}, {"scores": [None, "bad", {}, {"doc_id": "unknown", "score": 1}]},
    {"scores": [dict(doc_id="a", score=v) for v in
                (True, False, "NaN", "inf", -0.1, 1.1, [], None, "bad", 10**500)]},
])
def test_bad_scores_cannot_poison_cache(malformed):
    search.llm_call_json.side_effect = [malformed, {"scores": []}]
    for _ in range(3):
        assert search.layer2_score(QUERY, [{"id": "a"}], None, "local") == []
    assert search.llm_call_json.call_count == 2


def test_scores_max_resolved_sorted_stable_on_cached_reorder():
    docs = [dict(id=t) for t in "abcd"]
    search.llm_call_json.return_value = {"scores": [
        None, dict(doc_id="a", score=0), dict(doc_id="b", score="0.5"),
        dict(doc_id="[a]", score=0.5), dict(doc_id="c", score=1.0),
        dict(doc_id="d", score=0.49), dict(doc_id="a", score=True)]}
    assert ids(search.layer2_score(QUERY, docs, None, "m")) == ["c", "a", "b"]
    assert ids(search.layer2_score(QUERY, docs[::-1], None, "m", 2)) == ["c", "b"]
    search.llm_call_json.assert_called_once()


@pytest.mark.parametrize("payload,valid", [
    (None, True), ("", True), ("null", True), ("{}", True), ("sections: null", True),
    ("[]", False), ("false", False), ("0", False), ('""', False), ("word", False),
    ("sections: false", False), ("sections: [null]", False), ("sections: [{}]", False),
    ("sections: [{title: 1}]", False), ("sections: [{title: ok, page_range: []}]", False),
    ("sections: [{title: ok, page_range: null}]", True),
])
def test_real_yaml_optional_summary_vs_malformed(tmp_path, payload, valid):
    legacy(tmp_path, ["compiled"])
    path = tmp_path / "wiki/a.summary.yaml"
    if payload is None:
        path.unlink()
    else:
        path.write_text(payload, encoding="utf8")
        raw = yaml.safe_load(payload)
        if raw is not None:
            assert type(search.load_summary_full("a")) is type(raw)
    build = search._build_layer3_context_detailed
    docs = [dict(id="a")]
    assert bool(build(QUERY, docs, {}, require_nonempty_text=True)) is valid
    assert build(QUERY, docs, {})


@pytest.mark.parametrize("failure", [OSError(), UnicodeError(), yaml.YAMLError(), [], {"sections": [1]}])
def test_strict_snapshot_vs_legacy_errors(failure, monkeypatch):
    monkeypatch.setattr(search, "load_full_text", lambda _: "evidence")
    summary = Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=failure)
    monkeypatch.setattr(search, "load_summary_full", summary)

    def build():
        return search._build_layer3_context_detailed(QUERY, [dict(id="a")], {}, require_nonempty_text=True)

    assert build() is None
    with bind_snapshot(object()), pytest.raises(PublishError, match="snapshot_corrupt"):
        build()
    assert summary.call_count == 2
    assert search._extract_valid_sections(dict(sections=[None, dict(title="good")]), strict=False) == (
        True, "章节目录: good()")


@pytest.mark.parametrize("remaining", [1, 20])
def test_budget_exhaustion_header_or_whitespace_cannot_register(remaining, monkeypatch):
    docs = [dict(id=t) for t in "abcd"]
    header = "【文档: a】\n\n\n"
    size = 40000 - remaining - 3 * len(header) - 30000
    texts = dict(a="a"*15000, b="b"*15000, c="c"*size, d=" "*12+"hidden")
    assert all(0 < len(v) <= 15000 for v in texts.values())
    monkeypatch.setattr(search, "load_full_text", texts.get)
    monkeypatch.setattr(search, "load_summary_full", lambda _: {})
    with bind_snapshot(object()):
        used, conflicts, extra = main._context_for_stream(
            QUERY, docs, {}, [dict(doc_a="a", doc_b="d"), dict(doc_a="a", doc_b="b")])
    prompt, sources, included = extra["prepared_context"]
    assert included == used == docs[:3] and "文档: d" not in prompt and "[d]" not in sources
    assert conflicts == [dict(doc_a="a", doc_b="b")]


def request_stream(tc, route, history=None):
    if route == "qa":
        return tc.post(API+route, json=dict(query=QUERY, history=history or []))
    return tc.get(API+route, params={"q": QUERY})


def stream_events(tc, route, history=None):
    response = request_stream(tc, route, history)
    assert response.status_code == 200
    payloads = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    end = '{"type": "done"}' if route == "qa" else "[DONE]"
    assert payloads[-1] == end and payloads.count(end) == 1
    return [json.loads(row) for row in payloads[:-1]]


def deltas(events):
    return "".join(row.get("delta", row.get("text", "")) for row in events)


def check_sources(events, expected):
    citations = next(r["citations"] for r in events if r["type"] == "source")
    assert [c["doc_id"] for c in citations] == expected
    assert next(r["ids"] for r in events if r["type"] == "entity") == expected


@pytest.mark.parametrize("patched", [False, True])
def test_history_qa_end_to_end_retains_rank_21_and_raw_history(tmp_path, monkeypatch, patched):
    docs = deep_candidates()
    put(tmp_path / "wiki/index.yaml", dict(documents=docs))
    put(tmp_path / GLOBAL, siblings())
    (tmp_path / "raw").mkdir()
    for doc in docs:
        (tmp_path / "raw" / (doc["id"]+".txt")).write_text("body-" + doc["id"])
    if patched:
        monkeypatch.setattr(main, "layer1_filter", Mock(return_value=docs))
    with client(tmp_path) as tc:
        events = stream_events(tc, "qa", HISTORY)
    if patched:
        assert main.layer1_filter.call_args.kwargs["history"] == HISTORY
    check_sources(events, ["p0", "p1", "H"])
    assert "sibling" in " ".join(r.get("message", "") for r in events)
    assert "historic" in search.llm_call_json.call_args.args[3]
    prompt = search.llm_call_text_stream.call_args.args[3]
    assert "body-H" in prompt and "body-p2" not in prompt and "historic" in prompt


def patch_layers(monkeypatch, *, fallback=True):
    for module in (main, search):
        monkeypatch.setattr(module, "layer1_filter", lambda q, index, **kw: index["documents"])
        monkeypatch.setattr(module, "layer2_score", lambda q, docs, *a, **kw: [] if fallback else docs)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("error", ["empty", "timeout", "json"])
def test_stream_recoverable_scores_fallback_with_real_conflicts(tmp_path, audit_case, monkeypatch, route, error):
    a = audit_case
    a.run(a.row(), a.row("C", False))
    assert a.main.exists()
    patch_layers(monkeypatch)
    if error != "empty":
        failure = TimeoutError("private") if error == "timeout" else json.JSONDecodeError("private", "x", 0)
        monkeypatch.setattr(main, "layer2_score", Mock(side_effect=failure))
    with patch.object(search, "load_full_text", wraps=search.load_full_text) as body, \
            patch.object(search, "load_summary_full", wraps=search.load_summary_full) as summary, \
            client(tmp_path) as tc:
        events = stream_events(tc, route)
    assert "latency" in deltas(events) and "local-answer" in deltas(events)
    assert "private" not in deltas(events)
    for loader in (body, summary):
        assert loader.call_args_list == [call("doc_"+d) for d in "ABC"]
    search.llm_call_text_stream.assert_called_once()


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("v2,fallback", [(True, False), (True, True), (False, True)])
@pytest.mark.parametrize("empty", [True, False])
def test_stream_sources_match_body_or_stop(tmp_path, monkeypatch, route, v2, fallback, empty):
    legacy(tmp_path, ["compiled"]*2)
    (tmp_path / "raw/a.txt").write_text(" ")
    if empty:
        (tmp_path / "raw/b.txt").write_text("")
    if v2:
        tx.bootstrap(tmp_path, seed_mode="empty")
    patch_layers(monkeypatch, fallback=fallback)
    answer = Mock(wraps=main.layer3_answer_stream)
    monkeypatch.setattr(main, "layer3_answer_stream", answer)
    with client(tmp_path) as tc:
        events = stream_events(tc, route)
    text = deltas(events)
    if empty:
        assert "未找到" in text and "来源" not in text
        assert not any(e.get("type") in ("source", "entity") for e in events)
        answer.assert_not_called()
    else:
        assert "Titleb" in text and "Titlea" not in text
        if route == "qa":
            check_sources(events, ["b"])
        assert ids(answer.call_args.kwargs["prepared_context"][2]) == ["b"]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("stage", ["publish", "quota", "outer", "layer3", "layer3_quota"])
def test_sse_exceptions_fixed_safe_messages(tmp_path, monkeypatch, route, stage):
    legacy(tmp_path, ["compiled"])
    patch_layers(monkeypatch, fallback=False)
    error = PublishError("PRIVATE") if stage == "publish" else RuntimeError("PRIVATE")
    if "quota" in stage:
        error.status_code = 402
    answer = Mock(side_effect=error if stage.startswith("layer3") else None, return_value=[])
    monkeypatch.setattr(main, "layer3_answer_stream", answer)
    if stage in ("publish", "quota"):
        monkeypatch.setattr(main, "layer2_score", Mock(side_effect=error))
    if stage == "outer":
        monkeypatch.setattr(main, "_load_index", Mock(side_effect=error))
    with client(tmp_path) as tc:
        events = stream_events(tc, route)
    assert "PRIVATE" not in str(events)
    assert ("额度" if "quota" in stage else "请稍后重试") in deltas(events)
    if not stage.startswith("layer3"):
        answer.assert_not_called()
        assert "来源" not in deltas(events) and all(r.get("type") != "source" for r in events)


@pytest.mark.parametrize("route", ROUTES)
def test_corruption_before_sse_is_503(tmp_path, route):
    legacy(tmp_path, ["compiled"])
    tx.bootstrap(tmp_path, seed_mode="empty")
    with client(tmp_path) as tc:
        (tmp_path / store.PUB / "versions/a/V1/raw.txt").write_bytes(b"PRIVATE")
        response = request_stream(tc, route)
        assert response.status_code == 503 and response.json()["detail"]["code"] == "recovery_required"
        assert "PRIVATE" not in response.text


@pytest.mark.parametrize("v2,fallback", [(True, False), (True, True), (False, True)])
@pytest.mark.parametrize("empty", [False, True])
def test_sync_api_reuses_one_strict_context_and_isolated_log(tmp_path, monkeypatch, v2, fallback, empty):
    base = legacy(tmp_path, ["compiled"]*2)
    (base / "raw/a.txt").write_text(" ")
    if empty:
        (base / "raw/b.txt").write_text("")
    if v2:
        tx.bootstrap(base, seed_mode="empty")
    patch_layers(monkeypatch, fallback=fallback)
    monkeypatch.setattr(logger, "global_logger", logger.ActivityLogger(base / "wiki"))
    other = Path.cwd() / "wiki/log.md"
    before = other.read_bytes() if other.exists() else None
    with patch.object(search, "load_full_text", wraps=search.load_full_text) as body, \
            patch.object(search, "load_summary_full", wraps=search.load_summary_full) as summary, \
            client(base) as tc:
        response = tc.post(API+"search", json=dict(query=QUERY))
    assert response.status_code == 200
    result = response.json()
    assert body.call_args_list == summary.call_args_list == [call("a"), call("b")]
    if empty:
        search.llm_call_text_stream.assert_not_called()
        assert "未找到" in result["answer"] and result["sources"] == []
    else:
        assert "[b]" in result["answer"] and "[a]" not in result["answer"]
        assert "original-b" in search.llm_call_text_stream.call_args.args[3]
        assert [s["doc_id"] for s in result["sources"]] == ["b"]
    log = (base / "wiki/log.md").read_text(encoding="utf8")
    assert "search | current" in log and "Used docs: a" not in log
    assert not (base / "log.md").exists()
    assert (other.read_bytes() if other.exists() else None) == before
