"""
test_consistency.py — 一致性推理纯逻辑测试(Big-Loop #3)
覆盖:
  - find_contradiction_candidates: 从文档级关系 + 共享实体术语生成矛盾检测候选对
  - 纯逻辑,无 LLM、无文件 IO
"""
import sys
import json
from pathlib import Path
from unittest.mock import MagicMock

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pytest
import yaml
from hashlib import sha256

from scripts.consistency import (
    find_contradiction_candidates,
    detect_contradiction,
    detect_contradictions_batch,
    contradictions_for_docs,
)


class TestContradictionCandidates:
    """C-1: 矛盾检测候选对生成"""

    def test_same_topic_pair_is_candidate(self):
        """两文档 same_topic → 候选对"""
        kg_edges = [
            {"source": "doc_A", "target": "doc_B", "type": "same_topic", "confidence": 0.9},
        ]
        entity_relations = []
        pairs = find_contradiction_candidates(kg_edges, entity_relations)
        assert ("doc_A", "doc_B") in pairs or ("doc_B", "doc_A") in pairs

    def test_shared_entity_terms_make_candidate(self):
        """两文档无 same_topic 边,但都涉及同一实体(通过 entity_relations 关联同一术语)→ 候选"""
        kg_edges = []
        entity_relations = [
            {"source": "岸桥远控", "target": "5G专网", "type": "depends_on",
             "doc_id": "doc_A", "confidence": 0.9},
            {"source": "岸桥远控", "target": "5G专网", "type": "depends_on",
             "doc_id": "doc_B", "confidence": 0.9},
        ]
        pairs = find_contradiction_candidates(kg_edges, entity_relations)
        # doc_A 与 doc_B 都声明了相同实体关系 → 候选
        assert any(frozenset(p) == frozenset({"doc_A", "doc_B"}) for p in pairs)

    def test_no_overlap_no_candidate(self):
        """两文档无任何关联 → 无候选"""
        kg_edges = []
        entity_relations = [
            {"source": "X", "target": "Y", "type": "depends_on", "doc_id": "doc_A"},
        ]
        pairs = find_contradiction_candidates(kg_edges, entity_relations)
        assert pairs == []

    def test_dedup_pairs(self):
        """同一对文档不重复生成"""
        kg_edges = [
            {"source": "doc_A", "target": "doc_B", "type": "same_topic"},
            {"source": "doc_B", "target": "doc_A", "type": "supplements"},
        ]
        pairs = find_contradiction_candidates(kg_edges, [])
        # 去重后只有一对
        normalized = {frozenset(p) for p in pairs}
        assert len(normalized) == 1

    def test_empty_inputs(self):
        assert find_contradiction_candidates([], []) == []
        assert find_contradiction_candidates(None, None) == []

    def test_low_confidence_same_topic_excluded(self):
        """confidence < 0.7 的 same_topic 不算候选(弱关联)"""
        kg_edges = [
            {"source": "doc_A", "target": "doc_B", "type": "same_topic", "confidence": 0.5},
        ]
        pairs = find_contradiction_candidates(kg_edges, [])
        assert pairs == []


# ─── C-2: LLM 矛盾判定 ────────────────────────────────────────────────

def _mock_client_with_json(payload: dict):
    """构造一个 mock OpenAI client,其 chat.completions.create 返回给定 JSON。"""
    client = MagicMock()
    msg = MagicMock()
    msg.content = json.dumps(payload, ensure_ascii=False)  # msg 即 choice.message
    choice = MagicMock()
    choice.message = msg
    resp = MagicMock()
    resp.choices = [choice]
    client.chat.completions.create.return_value = resp
    return client


class TestDetectContradiction:
    """C-2: LLM 判定两文档矛盾 → 返回 has_conflict + 推理链。"""

    def test_detects_conflict(self, patch_consistency_paths):
        """LLM 判定冲突 → 返回 has_conflict=True + 推理链"""
        mod = patch_consistency_paths
        index = {"documents": [
            {"id": "doc_A", "title": "A", "abstract_short": "端到端延迟应低于10ms"},
            {"id": "doc_B", "title": "B", "abstract_short": "端到端延迟要求20ms以内"},
        ]}
        client = _mock_client_with_json({
            "has_conflict": True,
            "conflict_point": "端到端延迟要求",
            "reasoning_chain": "A说低于10ms,B说20ms以内,数值冲突",
            "confidence": 0.85,
        })
        result = detect_contradiction("doc_A", "doc_B", client, "m", index=index)
        assert result is not None
        assert result["has_conflict"] is True
        assert "10ms" in result["reasoning_chain"] or "冲突" in result["reasoning_chain"]
        assert result["confidence"] >= 0.7

    def test_no_conflict(self, patch_consistency_paths):
        """LLM 判定无冲突 → has_conflict=False"""
        index = {"documents": [
            {"id": "doc_A", "title": "A", "abstract_short": "讲网络架构"},
            {"id": "doc_B", "title": "B", "abstract_short": "讲机械结构"},
        ]}
        client = _mock_client_with_json({
            "has_conflict": False,
            "conflict_point": "",
            "reasoning_chain": "",
            "confidence": 0.9,
        })
        result = detect_contradiction("doc_A", "doc_B", client, "m", index=index)
        assert result is not None
        assert result["has_conflict"] is False

    def test_missing_doc_returns_none(self, patch_consistency_paths):
        """任一文档不在 index → None(不调 LLM)"""
        index = {"documents": [{"id": "doc_A", "title": "A", "abstract_short": "x"}]}
        client = MagicMock()
        result = detect_contradiction("doc_A", "doc_MISSING", client, "m", index=index)
        assert result is None
        client.chat.completions.create.assert_not_called()

    def test_bad_json_returns_none(self, patch_consistency_paths):
        """LLM 返回非 JSON → None(降级,不崩)"""
        index = {"documents": [
            {"id": "doc_A", "title": "A", "abstract_short": "x"},
            {"id": "doc_B", "title": "B", "abstract_short": "y"},
        ]}
        client = MagicMock()
        msg = MagicMock()
        msg.content = "这不是JSON"
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        client.chat.completions.create.return_value = resp
        result = detect_contradiction("doc_A", "doc_B", client, "m", index=index)
        assert result is None


class TestContradictionsForDocs:
    """contradictions_for_docs:从已知矛盾中筛选涉及给定文档集的(供 Layer3)。"""

    def test_both_docs_in_top_set_returned(self):
        """矛盾对的两个文档都在 Top 集合 → 命中"""
        contradictions = [
            {"doc_a": "A", "doc_b": "B", "conflict_point": "x"},
            {"doc_a": "C", "doc_b": "D", "conflict_point": "y"},
        ]
        hits = contradictions_for_docs(["A", "B", "E"], contradictions)
        assert len(hits) == 1
        assert hits[0]["conflict_point"] == "x"

    def test_only_one_doc_in_set_not_returned(self):
        """矛盾对只有一个文档在 Top 集合 → 不算(Top 内部无矛盾)"""
        contradictions = [
            {"doc_a": "A", "doc_b": "Z", "conflict_point": "x"},
        ]
        hits = contradictions_for_docs(["A", "B"], contradictions)
        assert hits == []

    def test_empty_top_set(self):
        assert contradictions_for_docs([], [{"doc_a": "A", "doc_b": "B"}]) == []


# ─── 批量化稽核(Loop #9,解决规模化瓶颈)─────────────────────────────────────

class TestBatchContradictionDetection:
    """detect_contradictions_batch: 多对一次 LLM,把 N 次调用降到 N/batch_size 次。"""

    def _client_returning_batch(self, results: list[dict]):
        """mock client,chat.completions.create 返回含 results 数组的 JSON。"""
        client = MagicMock()
        msg = MagicMock()
        msg.content = json.dumps({"results": results}, ensure_ascii=False)
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        client.chat.completions.create.return_value = resp
        return client

    def test_batch_reduces_llm_call_count(self, patch_consistency_paths):
        """5 对 + batch_size=5 → 仅 1 次 LLM 调用(而非 5 次)。"""
        mod = patch_consistency_paths
        index = {"documents": [
            {"id": f"doc_{i}", "title": f"T{i}", "abstract_short": f"摘要{i}"}
            for i in range(2)  # 2 docs → 1 pair, 放大用 below
        ]}
        # 构造 5 对(用 10 个文档)
        docs = [{"id": f"d{i}", "title": f"T{i}", "abstract_short": f"摘要{i}"} for i in range(10)]
        index = {"documents": docs}
        pairs = [(f"d{i}", f"d{i+1}") for i in range(0, 10, 2)]  # 5 对
        results = [{"doc_a": a, "doc_b": b, "has_conflict": False, "confidence": 0.9}
                   for a, b in pairs]
        client = self._client_returning_batch(results)

        out = detect_contradictions_batch(pairs, client, "m", index=index, batch_size=5)
        assert client.chat.completions.create.call_count == 1  # 5对1批=1次
        assert len(out) == 5

    def test_batch_splits_when_exceeding_batch_size(self, patch_consistency_paths):
        """12 对 + batch_size=5 → 3 次调用(5+5+2)。"""
        docs = [{"id": f"d{i}", "title": f"T{i}", "abstract_short": f"摘要{i}"} for i in range(24)]
        index = {"documents": docs}
        pairs = [(f"d{i}", f"d{i+1}") for i in range(0, 24, 2)]  # 12 对
        client = MagicMock()
        batches = [pairs[:5], pairs[5:10], pairs[10:]]
        client.chat.completions.create.side_effect = [
            self._client_returning_batch([
                dict(doc_a=a, doc_b=b, has_conflict=False, confidence=0.9) for a,b in batch
            ]).chat.completions.create.return_value for batch in batches
        ]
        out = detect_contradictions_batch(pairs, client, "m", index=index, batch_size=5)
        assert len(out) == 12 and all(r and r["has_conflict"] is False for r in out)
        for call, batch in zip(client.chat.completions.create.call_args_list, batches):
            prompt = call.kwargs["messages"][1]["content"]
            assert prompt.count("doc_a=") == len(batch)
            assert all(f"doc_a={a} doc_b={b}" in prompt for a,b in batch)
        assert client.chat.completions.create.call_count == 3  # ceil(12/5)=3

    def test_batch_preserves_verdicts(self, patch_consistency_paths):
        """批量返回的冲突判定正确映射到对应文档对。"""
        docs = [{"id": "d0", "title": "A", "abstract_short": "延迟10ms"},
                {"id": "d1", "title": "B", "abstract_short": "延迟20ms"},
                {"id": "d2", "title": "C", "abstract_short": "讲机械"}]
        index = {"documents": docs}
        pairs = [("d0", "d1"), ("d0", "d2")]
        results = [
            {"doc_a": "d0", "doc_b": "d1", "has_conflict": True,
             "conflict_point": "延迟", "reasoning_chain": "10ms vs 20ms", "confidence": 0.85},
            {"doc_a": "d0", "doc_b": "d2", "has_conflict": False, "confidence": 0.9},
        ]
        client = self._client_returning_batch(results)
        out = detect_contradictions_batch(pairs, client, "m", index=index, batch_size=5)
        conflict = [r for r in out if r and r.get("has_conflict")]
        assert len(conflict) == 1
        assert conflict[0]["conflict_point"] == "延迟"

    def test_batch_empty_pairs(self, patch_consistency_paths):
        client = MagicMock()
        out = detect_contradictions_batch([], client, "m", index={"documents": []})
        assert out == []
        client.chat.completions.create.assert_not_called()

    def test_batch_degrades_on_bad_json(self, patch_consistency_paths):
        """某批 LLM 返回非 JSON → 该批返回 None(不崩,降级)。"""
        docs = [{"id": "d0", "title": "A", "abstract_short": "x"},
                {"id": "d1", "title": "B", "abstract_short": "y"}]
        index = {"documents": docs}
        client = MagicMock()
        msg = MagicMock()
        msg.content = "这不是JSON"
        choice = MagicMock()
        choice.message = msg
        resp = MagicMock()
        resp.choices = [choice]
        client.chat.completions.create.return_value = resp
        out = detect_contradictions_batch([("d0", "d1")], client, "m", index=index, batch_size=5)
        # 坏 JSON → 该对结果为 None
        assert len(out) == 1
        assert out[0] is None


def assert_counts(r, status, judged, failed, pending, conflicts):
    assert r["run_status"] == status
    assert r["judged_count"] == r["candidates_checked"] == judged
    assert r["failed_count"] == failed and r["pending_count"] == pending
    assert r["candidates_total"] == len(r["pair_results"]) == judged + failed + pending
    assert r["total"] == r["conflicts_count"] == r["conflict_count"] == len(r["contradictions"]) == conflicts
    assert r["no_conflict_count"] == judged - conflicts
    assert r["duration_ms"] >= 0


@pytest.mark.parametrize("invalid", [
    {"has_conflict": "false"}, {"has_conflict": None}, {"confidence": True},
    {"confidence": "0.1"}, {"confidence": float("nan")}, {"confidence": float("inf")},
    {"confidence": -0.1}, {"confidence": 1.1}, {"doc_b": "OTHER"}, {"doc_a": []},
    {"conflict_point": []}, {"reasoning_chain": None},
])
def test_per_pair_strict_parse_isolation(audit_case, invalid):
    a = audit_case
    r = a.run({**a.row(), **invalid}, a.row("C", False))
    assert_counts(r, "partial", 1, 1, 0, 0)
    assert [p["outcome"] for p in r["pair_results"]] == ["parse_error", "no_conflict"]
    assert r["failed_pairs"][0]["retryable"] is True


def test_duplicate_reversed_missing_and_foreign(audit_case):
    a = audit_case
    a.seed(4)
    missing = a.row("C")
    del missing["has_conflict"]
    r = a.run(a.row(), dict(a.row("B", False), doc_a="doc_B", doc_b="doc_A"),
              missing, a.row("D"), a.row("Z"), None)
    assert_counts(r, "partial", 1, 3, 0, 1)
    assert r["contradictions"][0]["doc_b"] == "doc_D"


@pytest.mark.parametrize("status", [401, 403, 402, 500, 408])
def test_provider_isolation_abort_and_timeout(audit_case, status):
    a = audit_case
    a.seed(3)
    exc = (TimeoutError if status == 408 else Exception)("OPENAI_API_KEY https://SECRET")
    exc.status_code = status
    model = a.provider(a.response(a.row()), exc, a.response(a.row("D", False)))
    r = a.mod.run_consistency_check(model, "m", batch_size=1, timeout=7)
    fatal = status in (401, 402, 403)
    assert_counts(r, "partial", 1 if fatal else 2, 1, int(fatal), 1)
    assert r["batch_count"] == model.chat.completions.create.call_count == (2 if fatal else 3)
    assert all(c.kwargs["timeout"] == 7 for c in model.chat.completions.create.call_args_list)
    assert r["failed_pairs"][0]["outcome"] == ("timeout" if status == 408 else "llm_error")
    assert r["failed_pairs"][0]["retryable"] is True
    assert "SECRET" not in str(r) and "OPENAI" not in a.main.read_text(encoding="utf-8")


@pytest.mark.parametrize("file", ["wiki/index.yaml", "meta/relations/knowledge_graph.yaml",
                                  "meta/ontology/entity_relations.yaml"])
def test_bad_inputs_fail_and_archive(audit_case, tmp_path, file):
    a = audit_case
    (tmp_path / file).write_text("[")
    r = a.run()
    assert_counts(r, "failed", 0, 0, 0, 0)
    assert r["persisted"] and r["input_current"] is None and r["input_check_error"]
    assert (a.snapshots / "runs" / (r["run_id"] + ".yaml")).is_file()


def test_unreadable_raw_not_replaced_by_abstract(audit_case):
    a = audit_case
    p = a.raw / "doc_B.txt"
    p.unlink()
    p.mkdir()
    r = a.run(a.row(), a.row("C"))
    assert_counts(r, "partial", 1, 1, 0, 1)
    assert r["failed_pairs"][0]["outcome"] == "missing_evidence"
    assert r["input_current"] is None


def test_not_run_legacy_corrupt_read_only(audit_case):
    a = audit_case
    assert a.mod.load_contradictions()["run_status"] == "not_run"
    a.main.parent.mkdir()
    for text, status in [("contradictions: []\ntotal: 0", "legacy_unverified"),
                         ("contradictions: []\ntotal: 2", "corrupt_report"),
                         ("[", "corrupt_report")]:
        a.main.write_text(text)
        assert a.mod.load_contradictions()["run_status"] == status
        assert a.main.read_text() == text and not a.snapshots.exists()


def test_three_way_identity_and_immutable_snapshots(audit_case, monkeypatch):
    a = audit_case
    writes = []
    real = a.mod.durable_write_yaml
    def spy(path, data, **kw):
        writes.append((path.name, kw.get("no_overwrite", False)))
        return real(path, data, **kw)
    monkeypatch.setattr(a.mod, "durable_write_yaml", spy)
    first = a.run(a.row(), a.row("C", False))
    assert_counts(first, "completed", 2, 0, 0, 1)
    rid = first["run_id"]
    assert writes == [(rid + ".yaml", True), ("contradictions.yaml", False), ("published_state.yaml", False)]
    archive = a.snapshots / "runs" / (rid + ".yaml")
    digest = sha256(archive.read_bytes()).hexdigest()
    for status in ("partial", "failed", "no_candidates"):
        if status == "no_candidates":
            a.seed(0)
        r = a.run(a.row()) if status == "partial" else a.run()
        assert r["run_status"] == status
        state = yaml.safe_load((a.snapshots / "published_state.yaml").read_bytes())
        assert state["last_complete_run_id"] == rid and state["last_complete_run_sha256"] == digest
        assert state["confirmed_run_id"] == r["run_id"]
        current = a.snapshots / "runs" / (r["run_id"] + ".yaml")
        assert state["confirmed_run_sha256"] == sha256(current.read_bytes()).hexdigest()
        assert state["main_report_sha256"] == sha256(a.main.read_bytes()).hexdigest()
        assert sha256(archive.read_bytes()).hexdigest() == digest
        saved = yaml.safe_load(a.main.read_bytes())
        assert not saved.get("persisted") and "last_complete_report" not in saved["last_complete_report"]
    for delete in [False, True]:
        archive.unlink() if delete else archive.write_text("tampered")
        assert a.mod.load_contradictions()["last_complete_report"] == {
            "available": False, "reason": "snapshot_unavailable_or_corrupt", "run_id": rid}


@pytest.mark.parametrize("failure", ["archive", "main", "after_main", "state", "after_state"])
def test_publish_fault_and_recover_confirmed_pair_verdicts(audit_case, monkeypatch, failure):
    a = audit_case
    r1 = a.run(a.row(), a.row("C", False))
    r2 = a.run(a.row("B", False))
    before = (a.snapshots / "published_state.yaml").read_bytes()
    write = a.mod.durable_write_yaml
    def fault(path, data, **kwargs):
        kind = {"contradictions.yaml": "main", "published_state.yaml": "state"}.get(path.name, "archive")
        if failure == kind:
            raise OSError("SECRET")
        write(path, data, **kwargs)
        if failure == "after_" + kind:
            raise OSError("SECRET")
    with monkeypatch.context() as m:
        m.setattr(a.mod, "durable_write_yaml", fault)
        r3 = a.run(a.row(), a.row("C"))
    assert not r3["persisted"] and not r3["publish_confirmed"] and r3["persistence_error"]
    assert "SECRET" not in str(r3)
    assert r3["disk_state"] == ("unchanged" if failure in ("archive", "main") else "replaced_unverified")
    assert (a.snapshots / "published_state.yaml").read_bytes() == before
    read = a.mod.load_contradictions()
    assert read["run_id"] == r2["run_id"] and read["publish_confirmed"]
    assert read["last_complete_report"]["run_id"] == r1["run_id"]
    assert read["effective_contradictions"] == []
    r4 = a.run()
    assert_counts(r4, "failed", 0, 2, 0, 0)
    assert r4["effective_contradictions"] == []
    assert len(r4["effective_pair_verdicts"]) == 2
    assert all(v["outcome"] == "no_conflict" for v in r4["effective_pair_verdicts"].values())


def test_carry_forward_both_signs_change_after_excerpt_and_latest_negative(audit_case):
    a = audit_case
    r1 = a.run(a.row(), a.row("C"))
    r2 = a.run(a.row("B", False))
    r3 = a.run()
    for r in [r2, r3]:
        assert [c["doc_b"] for c in r["effective_contradictions"]] == ["doc_C"]
        assert r["effective_contradictions"][0]["source"] == "carried_forward"
    p = a.raw / "doc_C.txt"
    p.write_text(p.read_text() + "new tail")
    read = a.mod.load_contradictions()
    assert read["input_current"] is False and read["last_complete_report"]["input_current"] is False
    assert not read["effective_contradictions"]
    assert a.mod.extract_effective_contradictions(r3) == []
    assert len(a.mod.extract_effective_contradictions(r3, verify_live=False)) == 1
    r4 = a.run()
    assert not r4["effective_contradictions"] and r4["index_fingerprint"] != r1["index_fingerprint"]
    left, right = r1["pair_results"][1], r4["pair_results"][1]
    assert left["pair_evidence_hash"] != right["pair_evidence_hash"]
    assert left["evidence_excerpt_sha256"] == right["evidence_excerpt_sha256"]
    assert left["full_text_sha256"] != right["full_text_sha256"]


@pytest.mark.parametrize("change", ["kg", "entity", "model", "summary", "index", "rule"])
def test_live_fingerprint_and_per_pair_projection(audit_case, change, monkeypatch, tmp_path):
    a = audit_case
    r = a.run(a.row(), a.row("C"))
    if change == "kg":
        a.kg.write_text("edges: []")
    elif change == "entity":
        (tmp_path / "meta/ontology/entity_relations.yaml").write_text("edges: []")
    elif change == "model":
        monkeypatch.setenv("RELATE_MODEL", "new")
    elif change == "rule":
        monkeypatch.setattr(a.mod, "MIN_CONFIDENCE", 0.99)
    else:
        a.index.write_text(a.index.read_text().replace("doc_B short", "changed")
                           if change == "summary" else a.index.read_text() + "version: 2")
    assert a.mod.load_contradictions()["input_current"] is False
    assert len(a.mod.extract_effective_contradictions(r)) == {"kg": 0, "summary": 1}.get(change, 2)
    for untrusted in [{}, dict(r, publish_confirmed=False), dict(r, schema_version=1),
                      dict(r, run_status="legacy_unverified")]:
        assert a.mod.extract_effective_contradictions(untrusted, verify_live=False) == []


def test_first_main_replaced_without_confirmation_is_never_trusted(audit_case, monkeypatch):
    a = audit_case
    real = a.mod.durable_write_yaml
    def fault(path, data, **kw):
        real(path, data, **kw)
        if path == a.main:
            raise OSError("fsync")
    monkeypatch.setattr(a.mod, "durable_write_yaml", fault)
    r = a.run(a.row(), a.row("C"))
    assert not r["publish_confirmed"] and r["disk_state"] == "replaced_unverified"
    assert not a.mod.load_contradictions()["publish_confirmed"]


def test_confirmed_archive_survives_unrelated_unconfirmed_run_removal(audit_case, monkeypatch):
    a = audit_case
    first = a.run(a.row(), a.row("C"))
    second = a.run(a.row("B", False))
    real = a.mod.durable_write_yaml
    def fault(path, data, **kw):
        if path.name == "published_state.yaml":
            raise OSError
        real(path, data, **kw)
    with monkeypatch.context() as m:
        m.setattr(a.mod, "durable_write_yaml", fault)
        third = a.run(a.row(), a.row("C", False))
    (a.snapshots / "runs" / (third["run_id"] + ".yaml")).unlink()
    read = a.mod.load_contradictions()
    assert read["run_id"] == second["run_id"]
    assert read["last_complete_report"]["run_id"] == first["run_id"]
    fourth = a.run()
    assert [x["doc_b"] for x in fourth["effective_contradictions"]] == ["doc_C"]
    by_doc = {v["doc_b"]: v for v in fourth["effective_pair_verdicts"].values()}
    assert by_doc["doc_B"]["verified_run_id"] == second["run_id"]
    assert by_doc["doc_C"]["verified_run_id"] == first["run_id"]
    assert by_doc["doc_C"]["verdict_seq"] < by_doc["doc_B"]["verdict_seq"]


@pytest.mark.parametrize("tamper", ["digest", "run", "main", "count"])
def test_current_corruption_fails_closed(audit_case, tamper):
    a = audit_case
    r = a.run(a.row(), a.row("C"))
    state = a.snapshots / "published_state.yaml"
    if tamper == "digest":
        data = yaml.safe_load(state.read_bytes())
        data["confirmed_run_sha256"] = "f" * 64
        state.write_text(yaml.safe_dump(data))
    elif tamper == "run":
        (a.snapshots / "runs" / (r["run_id"] + ".yaml")).write_text("[]")
    else:
        data = yaml.safe_load(a.main.read_bytes())
        data["judged_count" if tamper == "count" else "model"] = 999
        a.main.write_text(yaml.safe_dump(data))
    read = a.mod.load_contradictions()
    assert read["run_status"] == "corrupt_report" and not read["publish_confirmed"]
    assert not a.mod.extract_effective_contradictions(read)


def test_no_complete_reference_regression_after_corrupt_main(audit_case):
    a = audit_case
    first = a.run(a.row(), a.row("C"))
    a.main.write_text("[")
    assert a.mod.load_contradictions()["run_status"] == "corrupt_report"
    failed = a.run()
    assert failed["last_complete_report"]["run_id"] == first["run_id"]
    assert len(failed["effective_contradictions"]) == 2


def test_model_configuration_removed_invalidates_fingerprint(audit_case, monkeypatch):
    a = audit_case
    a.run(a.row(), a.row("C"))
    monkeypatch.delenv("RELATE_MODEL")
    assert a.mod.load_contradictions()["input_current"] is False


def test_disk_becomes_unreadable_after_main(audit_case, monkeypatch):
    a = audit_case
    a.run(a.row(), a.row("C"))
    real = a.mod.durable_write_yaml
    def fault(path, data, **kw):
        real(path, data, **kw)
        if path == a.main:
            path.write_text("[")
            raise OSError
    monkeypatch.setattr(a.mod, "durable_write_yaml", fault)
    result = a.run()
    assert result["disk_state"] == "unreadable" and not result["publish_confirmed"]


@pytest.mark.parametrize("status", [401, 403, 402, 429])
def test_manual_recovery_after_fatal_batch(audit_case, status):
    a = audit_case
    a.seed(6)
    error = Exception("SECRET")
    error.status_code = status
    if status == 429:
        error.body = {"error": {"code": "insufficient_quota"}}
    original = a.provider(a.response(a.row(), a.row("C", False)), error)
    first = a.mod.run_consistency_check(original, "m", batch_size=2)
    assert_counts(first, "partial", 2, 2, 2, 1)
    assert original.chat.completions.create.call_count == 2
    assert all(p["retryable"] for p in first["failed_pairs"])
    model = a.provider(a.response(*(a.row(b, False) for b in "DEFG")))
    retry = a.mod.run_consistency_check(model, "m", retry_failed_only=True, base_run_id=first["run_id"])
    assert_counts(retry, "completed", 6, 0, 0, 1)
    assert model.chat.completions.create.call_count == 1
    prompt = model.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert "doc_B" not in prompt and "doc_C" not in prompt
    assert prompt.count("doc_a=") == 4 and all("doc_b=doc_" + b in prompt for b in "DEFG")
    assert retry["pair_results"][:2] == first["pair_results"][:2]
    with pytest.raises(a.mod.ConsistencyConflict, match="no_retryable_pairs"):
        a.mod.run_consistency_check(model, "m", retry_failed_only=True, base_run_id=retry["run_id"])


@pytest.mark.parametrize("phase", ["after_state", "verify", "before_commit"])
@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("first", [False, True])
def test_publication_window_never_propagates_unconfirmed_runs(audit_case, monkeypatch, phase, crash, first):
    a = audit_case
    if not first:
        complete = a.run(a.row(), a.row("C"))
        previous = a.run(a.row("B", False))
    state = a.snapshots / "published_state.yaml"
    write, read = a.mod.durable_write_yaml, Path.read_bytes

    class PowerLoss(BaseException):
        pass

    def interrupt(*args, **kw):
        raise PowerLoss() if crash else OSError("simulated failure")

    # Two consecutive failed publications, one false green and one false positive.
    for hit in (False, True):
        armed = False

        def fault(path, data, **kw):
            nonlocal armed
            write(path, data, **kw)
            if path == state:
                if phase == "after_state":
                    interrupt()
                armed = True

        def read_fault(path):
            nonlocal armed
            if armed and path == state:
                armed = False
                interrupt()
            return read(path)

        with monkeypatch.context() as m:
            m.setattr(a.mod, "durable_write_yaml", fault)
            if phase == "verify":
                m.setattr(Path, "read_bytes", read_fault)
            if phase == "before_commit":
                m.setattr(a.mod.Store, "_commit", interrupt, raising=False)
            if crash:
                with pytest.raises(PowerLoss):
                    a.run(a.row("B", hit), a.row("C", hit))
            else:
                failed = a.run(a.row("B", hit), a.row("C", hit))
                assert not failed["persisted"] and not failed["publish_confirmed"]
                assert failed["effective_contradictions"] == []
        loaded = a.mod.load_contradictions()
        assert loaded["disk_state"] == "replaced_unverified"
        if first:
            assert not loaded["publish_confirmed"] and not loaded["effective_contradictions"]
            assert not loaded.get("last_complete_report")
        else:
            assert loaded["run_id"] == previous["run_id"]
            assert loaded["last_complete_report"]["run_id"] == complete["run_id"]
            assert [x["doc_b"] for x in loaded["effective_contradictions"]] == ["doc_C"]
    merged = a.run()
    assert [x["doc_b"] for x in merged["effective_contradictions"]] == ([] if first else ["doc_C"])
    if not first:
        assert merged["last_complete_report"]["run_id"] == complete["run_id"]
        assert any(x["outcome"] == "no_conflict" and x["doc_b"] == "doc_B"
                   for x in merged["effective_pair_verdicts"].values())


@pytest.mark.parametrize("recovery", ["identical", "edited", "deleted"])
def test_transient_evidence_suspends_only_until_reverified(audit_case, monkeypatch, recovery):
    a = audit_case
    original = a.run(a.row(), a.row("C"))
    read = Path.read_bytes
    target = a.raw / "doc_B.txt"

    def deny(path):
        if path == target:
            raise PermissionError()
        return read(path)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", deny)
        partial = a.run(a.row("C", False))
        assert_counts(partial, "partial", 1, 1, 0, 0)
        assert partial["input_current"] is None
        assert partial["effective_contradictions"] == a.mod.load_contradictions()["effective_contradictions"] == []
        assert partial["failed_pairs"][0]["outcome"] == "missing_evidence"
    if recovery == "edited":
        target.write_text(target.read_text() + "new tail")
    if recovery == "deleted":
        a.index.write_text("documents: [{id: doc_A}, {id: doc_C}]")
    live = a.mod.load_contradictions()
    expected = ["doc_B"] if recovery == "identical" else []
    assert [p["doc_b"] for p in live["effective_contradictions"]] == expected
    if expected:
        assert live["last_complete_report"]["input_current"]
        assert live["effective_contradictions"][0]["verified_run_id"] == original["run_id"]
    with pytest.raises(a.mod.ConsistencyConflict, match="input_changed"):
        a.run(retry_failed_only=True, base_run_id=partial["run_id"])
    assert [p["doc_b"] for p in a.run()["effective_contradictions"]] == expected


@pytest.mark.parametrize("retry_only", [False, True])
def test_no_client_skips_publication_even_with_retry_base(audit_case, monkeypatch, retry_only):
    a = audit_case
    complete = a.run(a.row(), a.row("C"))
    partial = a.run(a.row())
    store = a.mod._store()
    before = store.identity()
    publish = MagicMock(side_effect=AssertionError("no client must not publish"))
    monkeypatch.setattr(a.mod.Store, "publish", publish)
    failed = a.mod.run_consistency_check(None, "m", retry_failed_only=retry_only,
                                         base_run_id=partial["run_id"] if retry_only else None)
    publish.assert_not_called()
    assert failed["status"] == "error" and failed["error_code"] == "llm_configuration"
    assert failed["run_status"] == "failed" and not failed.get("run_id")
    assert failed["persisted"] is failed["publish_confirmed"] is False
    assert failed["candidates_checked"] == failed["total"] == 0
    assert failed["contradictions"] == failed["effective_contradictions"] == []
    assert failed["last_complete_report"]["run_id"] == complete["run_id"]
    assert store.identity() == before


def test_client_absent_manual_retry_and_evidence_policy(audit_case):
    a = audit_case
    a.seed(6)
    failed = a.mod.run_consistency_check(None, "m", batch_size=2)
    assert not a.main.exists() and not a.snapshots.exists()
    assert failed["run_status"] == "failed" and not failed.get("run_id")
    assert failed["last_complete_report"] is None
    pairs = [("doc_A", "doc_" + b) for b in "BCDEFG"]
    rows = a.mod.detect_contradictions_batch_detailed(pairs, None, "m", batch_size=2)
    assert [p["outcome"] for p in rows] == ["llm_error"] * 2 + ["pending"] * 4
    assert all(p["retryable"] is True for p in rows)
    path = a.raw / "doc_B.txt"
    path.unlink()
    path.mkdir()
    missing = a.run(*(a.row(b, False) for b in "CDEFG"), batch_size=6)
    assert missing["failed_pairs"][0]["retryable"] is False
    with pytest.raises(a.mod.ConsistencyConflict, match="no_retryable_pairs"):
        a.run(retry_failed_only=True, base_run_id=missing["run_id"])


@pytest.mark.parametrize("phase", ["after_state", "before_switch", "after_switch"])
def test_real_process_exit_at_confirmation_boundary(audit_case, tmp_path, phase):
    import subprocess
    a = audit_case
    complete = a.run(a.row(), a.row("C"))
    prior = a.run(a.row("B", False))
    # os._exit bypasses rollback, finally blocks and buffered IO.
    program = r"""
import json, os, sys
from pathlib import Path
from unittest.mock import MagicMock
sys.path.insert(0, sys.argv[1])
import scripts.consistency as c
phase = sys.argv[2]
base = Path.cwd()
write, replace = c.durable_write_yaml, os.replace

def faulty_write(path, data, **kw):
    write(path, data, **kw)
    if phase == "after_state" and path.name == "published_state.yaml":
        os._exit(87)

def boundary(source, target):
    final = Path(source).name == "publication.ready"
    if final and phase == "before_switch":
        os._exit(87)
    replace(source, target)
    if final and phase == "after_switch":
        os._exit(87)

c.durable_write_yaml, os.replace = faulty_write, boundary
client = MagicMock()
client.chat.completions.create.return_value.choices[0].message.content = json.dumps({
    "results": [dict(doc_a="doc_A", doc_b="doc_" + b, has_conflict=False, confidence=1) for b in "BC"]
})
with c.audit_context(base=base):
    c.run_consistency_check(client, "m")
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program, _ROOT, phase],
                            cwd=tmp_path, capture_output=True, timeout=20)
    assert result.returncode == 87, result.stderr
    read = a.mod.load_contradictions()
    if phase == "after_switch":
        assert read["disk_state"] == "confirmed" and read["run_status"] == "completed"
        assert read["total"] == 0 and read["run_id"] == read["last_complete_report"]["run_id"]
        assert not a.run()["effective_contradictions"]
    else:
        assert read["disk_state"] == "replaced_unverified"
        assert read["run_id"] == prior["run_id"]
        assert read["last_complete_report"]["run_id"] == complete["run_id"]
        assert [r["doc_b"] for r in a.run()["effective_contradictions"]] == ["doc_C"]


@pytest.mark.parametrize("sync_error", [False, True])
def test_publication_syncs_decision_parent(audit_case, monkeypatch, sync_error):
    from api import durable_fs

    a = audit_case
    store = a.mod._store()
    posix = MagicMock()
    posix.name = "posix"
    posix.O_RDONLY = 0
    posix.open.return_value = 71
    if sync_error:
        posix.fsync.side_effect = OSError("directory fsync failed")
    inner = MagicMock(wraps=durable_fs._fsync_parent_directory)

    def sync_decision(path):
        # Exercise both real helpers, substituting POSIX syscalls only for this final sync.
        with monkeypatch.context() as m:
            m.setattr(durable_fs, "os", posix)
            m.setattr(durable_fs, "_fsync_parent_directory", inner)
            durable_fs.fsync_parent_directory(path)

    outer = MagicMock(side_effect=sync_decision)
    monkeypatch.setattr(a.mod, "fsync_parent_directory", outer)
    report = a.run(a.row(), a.row("C", False))
    outer.assert_called_once_with(store.decision)
    inner.assert_called_once_with(store.decision)
    assert Path(inner.call_args.args[0]).parent == store.decision.parent == a.snapshots
    posix.open.assert_called_once_with(str(a.snapshots), posix.O_RDONLY)
    posix.fsync.assert_called_once_with(71)
    posix.close.assert_called_once_with(71)
    assert report["persisted"] and report["publish_confirmed"] and report["disk_state"] == "confirmed"
    assert report.get("durability_warning") == ("directory_sync_failed" if sync_error else None)
    loaded = a.mod.load_contradictions()
    assert loaded["publish_confirmed"] and loaded["run_id"] == report["run_id"]


def test_committed_switch_cannot_be_reported_as_failed(audit_case, monkeypatch):
    a = audit_case
    a.run(a.row(), a.row("C"))
    commit = a.mod.Store._commit

    def interrupt_after_switch(store, state):
        commit(store, state)
        raise OSError("after the final switch")

    monkeypatch.setattr(a.mod.Store, "_commit", interrupt_after_switch)
    result = a.run(a.row("B", False), a.row("C", False))
    loaded = a.mod.load_contradictions()
    assert result["publish_confirmed"] and result["persisted"] and result["durability_warning"]
    assert result["run_id"] == loaded["run_id"] == loaded["last_complete_report"]["run_id"]
    assert loaded["publish_confirmed"] and loaded["effective_contradictions"] == []
