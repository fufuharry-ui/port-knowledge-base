import os
import pytest
from pathlib import Path
from unittest.mock import patch
import yaml

from scripts.lint import Linter

@pytest.fixture
def temp_workspace(tmp_path):
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    relations_dir = meta_dir / "relations"
    relations_dir.mkdir()
    
    (wiki_dir / "index.yaml").write_text(yaml.safe_dump({
        "documents": [{"id": name} for name in "ABC"]
    }), encoding="utf-8")
    (relations_dir / "knowledge_graph.yaml").write_text(yaml.safe_dump({
        "edges": [{"source": a, "target": b} for a, b in ["AB", "BA", "CC", "CZ", "ZC"]]
    }), encoding="utf-8")

    # 3. 模拟 global_ontology.yaml
    ontology = {
        "terms": {
            "岸桥": {"description": "..."}
        }
    }
    ontology_dir = meta_dir / "ontology"
    ontology_dir.mkdir(parents=True, exist_ok=True)
    with open(ontology_dir / "global_ontology.yaml", "w", encoding="utf-8") as f:
        yaml.dump(ontology, f, allow_unicode=True)
        
    return tmp_path

def test_detect_orphan_pages(temp_workspace):
    linter = Linter(base_dir=temp_workspace)
    orphans = linter.detect_orphan_pages()
    
    assert orphans == ["C"]

@patch("scripts.lint.llm_call_json")
def test_detect_contradictions(mock_llm, temp_workspace):
    # Mock LLM 返回矛盾
    mock_llm.return_value = {
        "contradictions": [
            {"docs": ["A", "B"], "conflict": "关于延迟要求的描述不一致"}
        ]
    }
    
    linter = Linter(base_dir=temp_workspace)
    # mock client
    class MockClient: pass
    
    contradictions = linter.detect_contradictions(client=MockClient(), model="test-model")
    assert len(contradictions) == 1
    assert "A" in contradictions[0]["docs"]
    assert "B" in contradictions[0]["docs"]


def test_kg_authority_empty_corrupt_and_fallback(temp_workspace):
    lint = Linter(temp_workspace)
    rel = lint.meta_dir / "relations"
    kg = rel / "knowledge_graph.yaml"
    (rel / "C.relations.yaml").write_text("doc_id: C\nrelations: [{target_doc_id: A}]")
    assert lint.detect_orphan_pages() == ["C"]
    kg.write_text("edges: []")
    assert lint.detect_orphan_pages() == ["A", "B", "C"]
    for invalid in ("[", "edges: {}", "edges: [{}]", "{}", "edges: [null]"):
        kg.write_text(invalid)
        report = lint.run_lint(contradictions=[])
        assert report["orphans_status"] == "failed"
        assert report["orphans_error"] == "kg_corrupt" and report["orphans_count"] is None
    kg.unlink()
    assert lint.detect_orphan_pages() == ["B"]
    assert lint.run_lint(contradictions=[])["relations_source"] == "per_doc_fallback"
    (rel / "C.relations.yaml").unlink()
    assert lint.run_lint(contradictions=[])["orphans_error"] == "relations_unavailable"


@pytest.mark.parametrize("text", [None, "[", "{}", "documents: [{}]", "documents: [{id: A},{id: A}]"])
def test_invalid_index_never_means_zero(temp_workspace, text):
    p = temp_workspace / "wiki/index.yaml"
    p.unlink() if text is None else p.write_text(text)
    report = Linter(temp_workspace).run_lint()
    assert report["orphans_status"] == "failed" and report["orphans_count"] is None
    assert report["orphans_error"] == ("index_missing" if text is None else "index_corrupt")
    assert report["overall_status"] == "failed"


@pytest.mark.parametrize("bad", [{}, None, {"contradictions": {}}, {"contradictions": [None]},
                                 {"contradictions": [{"docs": ["A"], "conflict": "x"}]},
                                 {"contradictions": [{"docs": ["A","B"], "conflict": ""}]}])
def test_bad_lint_json_is_not_zero(temp_workspace, bad):
    with patch("scripts.lint.get_llm_client"), patch("scripts.lint.llm_call_json", return_value=bad):
        result = Linter(temp_workspace).run_lint()
    assert result["contradictions_status"] == "failed"
    assert result["contradictions_count"] is None and result["overall_status"] == "partial"


def test_sample_and_independent_io(temp_workspace, monkeypatch):
    import scripts.logger as logger
    lint = Linter(temp_workspace)
    (lint.wiki_dir / "index.yaml").write_text(yaml.safe_dump({
        "documents": [{"id": str(i)} for i in range(13)]}))
    with patch("scripts.lint.get_llm_client"), patch("scripts.lint.llm_call_json",
            return_value={"contradictions": []}) as model:
        with patch.object(logger.global_logger, "log", side_effect=OSError("SECRET")):
            report = lint.run_lint()
        assert model.call_count == 1 and model.call_args.args[3].count("doc_id:") == 10
    assert report["contradictions_checked_docs"] == 10 and report["contradictions_total_docs"] == 13
    assert report["missing_concepts_status"] == "not_evaluated"
    assert report["missing_concepts_count"] is None
    assert report["persisted"] and not report["log_recorded"] and report["log_error"]
    path = next(lint.wiki_dir.glob("lint_report_*.md"))
    body = path.read_text(encoding="utf-8")
    assert "10/13" in body and report["run_id"] in body and "未评估" in body
    assert "SECRET" not in str(report)
    with patch("api.durable_fs.durable_write_bytes", side_effect=OSError("SECRET")):
        error = lint.run_lint(contradictions=[])
    assert not error["persisted"] and error["persistence_error"] and error["log_recorded"]
    assert path.read_text(encoding="utf-8") == body and "SECRET" not in str(error)


@pytest.mark.parametrize("empty", [True, False])
@pytest.mark.parametrize("bad", ["kg", "unreadable", "yaml", "doc", "relations"])
def test_any_damaged_relation_blocks_orphan_statistics(temp_workspace, empty, bad):
    lint = Linter(temp_workspace)
    if empty:
        (lint.wiki_dir / "index.yaml").write_text("documents: []")
    rel = lint.meta_dir / "relations"
    kg = rel / "knowledge_graph.yaml"
    if bad == "kg":
        kg.write_text("[")
    else:
        kg.unlink()
        (rel / "A.relations.yaml").write_text("doc_id: A\nrelations: []")
        path = rel / "B.relations.yaml"
        if bad == "unreadable":
            path.mkdir()
        else:
            path.write_text({"yaml": "[", "doc": "doc_id: ' '\nrelations: []",
                             "relations": "doc_id: B\nrelations: [{}]"}[bad])
    report = lint.run_lint(contradictions=[])
    assert report["orphans_status"] == "failed" and report["orphans_count"] is None
    assert report["orphans_error"] == ("kg_corrupt" if bad == "kg" else "per_doc_corrupt")
    assert "检测失败" in next(lint.wiki_dir.glob("lint_report_*.md")).read_text(encoding="utf-8")
