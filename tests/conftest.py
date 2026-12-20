"""
conftest.py — 共享 Pytest Fixtures
提供临时目录、module path patching 等。
不包含样本数据——样本数据在 sample_data.py 中。
"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock
from datetime import datetime, timezone, timedelta

import pytest
import yaml

# 让 tests/sample_data.py 可直接 import
_tests_dir = str(Path(__file__).parent)
if _tests_dir not in sys.path:
    sys.path.insert(0, _tests_dir)

TZ_CST = timezone(timedelta(hours=8))


@pytest.fixture()
def project_dir(tmp_path):
    """在 tmp_path 中创建完整的知识库目录骨架"""
    (tmp_path / "raw").mkdir()
    (tmp_path / "wiki").mkdir()
    (tmp_path / "meta" / "ontology").mkdir(parents=True)
    (tmp_path / "meta" / "relations").mkdir(parents=True)
    (tmp_path / "originals").mkdir()
    (tmp_path / "scripts").mkdir()

    with open(tmp_path / "wiki" / "index.yaml", "w", encoding="utf-8") as f:
        yaml.dump({"documents": []}, f, allow_unicode=True)

    with open(tmp_path / "meta" / "ontology" / "global_ontology.yaml", "w", encoding="utf-8") as f:
        yaml.dump({
            "ontology_tree": [
                {"term": "智慧港口", "parent": None, "definition": "测试根节点", "children": [
                    {"term": "港口自动化", "parent": "智慧港口", "definition": "自动化", "children": []},
                ]},
            ],
            "last_updated": datetime.now(TZ_CST).isoformat(),
            "total_nodes": 2,
            "version": "test",
        }, f, allow_unicode=True)

    with open(tmp_path / "meta" / "relations" / "knowledge_graph.yaml", "w", encoding="utf-8") as f:
        yaml.dump({"edges": []}, f, allow_unicode=True)

    return tmp_path


def _ensure_scripts_importable():
    """确保 scripts/ 可作为 Python 包导入"""
    project_root = Path(__file__).parent.parent
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))


@pytest.fixture()
def patch_ingest_paths(project_dir, monkeypatch):
    _ensure_scripts_importable()
    import scripts.ingest as mod
    monkeypatch.setattr(mod, "BASE_DIR", project_dir)
    monkeypatch.setattr(mod, "RAW_DIR", project_dir / "raw")
    monkeypatch.setattr(mod, "ORIGINALS_DIR", project_dir / "originals")
    monkeypatch.setattr(mod, "WIKI_DIR", project_dir / "wiki")
    monkeypatch.setattr(mod, "INDEX_FILE", project_dir / "wiki" / "index.yaml")
    # UAT Big-Loop: ingest_file() 内 `from scripts.logger import global_logger`
    # 在调用时解析模块属性;global_logger 用相对路径 "wiki/log.md"(按 CWD 解析)。
    # 若不隔离,测试的审计会写到真实仓库 wiki/log.md。按调用时解析语义,
    # patch 模块属性即可让 ingest_file 拿到 sandbox logger。
    import scripts.logger as logger_mod
    sandbox_logger = logger_mod.ActivityLogger(project_dir / "wiki")
    monkeypatch.setattr(logger_mod, "global_logger", sandbox_logger)
    return mod


@pytest.fixture()
def patch_compile_paths(project_dir, monkeypatch):
    _ensure_scripts_importable()
    import scripts.compile as mod
    monkeypatch.setattr(mod, "BASE_DIR", project_dir)
    monkeypatch.setattr(mod, "RAW_DIR", project_dir / "raw")
    monkeypatch.setattr(mod, "WIKI_DIR", project_dir / "wiki")
    monkeypatch.setattr(mod, "META_DIR", project_dir / "meta")
    monkeypatch.setattr(mod, "ONTOLOGY_DIR", project_dir / "meta" / "ontology")
    monkeypatch.setattr(mod, "INDEX_FILE", project_dir / "wiki" / "index.yaml")
    monkeypatch.setattr(mod, "GLOBAL_ONTOLOGY_FILE",
                        project_dir / "meta" / "ontology" / "global_ontology.yaml")
    return mod


@pytest.fixture()
def patch_search_paths(project_dir, monkeypatch):
    _ensure_scripts_importable()
    import scripts.search as mod
    monkeypatch.setattr(mod, "BASE_DIR", project_dir)
    monkeypatch.setattr(mod, "RAW_DIR", project_dir / "raw")
    monkeypatch.setattr(mod, "WIKI_DIR", project_dir / "wiki")
    monkeypatch.setattr(mod, "INDEX_FILE", project_dir / "wiki" / "index.yaml")
    # Big-Loop #1: 检索层读取全局本体做查询扩展,必须同步 patch 隔离
    monkeypatch.setattr(mod, "GLOBAL_ONTOLOGY_FILE",
                        project_dir / "meta" / "ontology" / "global_ontology.yaml")
    return mod


@pytest.fixture()
def patch_relate_paths(project_dir, monkeypatch):
    _ensure_scripts_importable()
    import scripts.relate as mod
    monkeypatch.setattr(mod, "BASE_DIR", project_dir)
    monkeypatch.setattr(mod, "WIKI_DIR", project_dir / "wiki")
    monkeypatch.setattr(mod, "RELATIONS_DIR", project_dir / "meta" / "relations")
    monkeypatch.setattr(mod, "INDEX_FILE", project_dir / "wiki" / "index.yaml")
    monkeypatch.setattr(mod, "KG_FILE",
                        project_dir / "meta" / "relations" / "knowledge_graph.yaml")
    # Big-Loop #2: 实体关系抽取的路径常量(隔离)
    monkeypatch.setattr(mod, "ONTOLOGY_DIR", project_dir / "meta" / "ontology")
    monkeypatch.setattr(mod, "ENTITY_RELATIONS_FILE",
                        project_dir / "meta" / "ontology" / "entity_relations.yaml")
    return mod


@pytest.fixture()
def patch_consistency_paths(project_dir, monkeypatch):
    """Big-Loop #3: 一致性模块的路径常量(隔离)。"""
    _ensure_scripts_importable()
    import scripts.consistency as mod
    monkeypatch.setattr(mod, "BASE_DIR", project_dir)
    monkeypatch.setattr(mod, "META_DIR", project_dir / "meta")
    monkeypatch.setattr(mod, "WIKI_DIR", project_dir / "wiki")
    monkeypatch.setattr(mod, "RAW_DIR", project_dir / "raw")
    monkeypatch.setattr(mod, "INDEX_FILE", project_dir / "wiki" / "index.yaml")
    monkeypatch.setattr(mod, "CONSISTENCY_DIR", project_dir / "meta" / "consistency")
    monkeypatch.setattr(mod, "CONTRADICTIONS_FILE",
                        project_dir / "meta" / "consistency" / "contradictions.yaml")
    return mod


@pytest.fixture()
def mock_llm_client():
    return MagicMock()


@pytest.fixture(autouse=True)
def isolate_audit_paths(tmp_path, monkeypatch):
    """Default paths for API, CLI hints and runtime snapshots stay inside each test."""
    import scripts.consistency as mod
    import scripts.logger as logger

    for name, relative in {
        "BASE_DIR": ".", "WIKI_DIR": "wiki", "RAW_DIR": "raw", "META_DIR": "meta",
        "INDEX_FILE": "wiki/index.yaml", "CONSISTENCY_DIR": "meta/consistency",
        "CONTRADICTIONS_FILE": "meta/consistency/contradictions.yaml",
    }.items():
        monkeypatch.setattr(mod, name, tmp_path / relative)
    monkeypatch.setattr(logger, "global_logger", logger.ActivityLogger(tmp_path))


@pytest.fixture
def audit_case(tmp_path, monkeypatch):
    """A star graph with real evidence on disk and a controlled provider boundary."""
    import json
    from types import SimpleNamespace
    import scripts.consistency as mod

    monkeypatch.setenv("RELATE_MODEL", "m")
    kg = tmp_path / "meta/relations/knowledge_graph.yaml"
    index = tmp_path / "wiki/index.yaml"
    raw = tmp_path / "raw"
    for directory in (kg.parent, index.parent, raw, tmp_path / "meta/ontology"):
        directory.mkdir(parents=True, exist_ok=True)

    def seed(n=2):
        ids = ["doc_" + chr(65+i) for i in range(n+1)]
        index.write_text(yaml.safe_dump({"documents": [
            dict(id=d, abstract_short=d + " short") for d in ids]}), encoding="utf-8")
        kg.write_text(yaml.safe_dump({"edges": [
            dict(source=ids[0], target=d, type="same_topic") for d in ids[1:]]}))
        for d in ids:
            (raw / f"{d}.txt").write_text(d * 500)
        return ids

    def row(b="B", conflict=True):
        return dict(doc_a="doc_A", doc_b="doc_" + b, has_conflict=conflict,
                    conflict_point="latency" if conflict else "",
                    reasoning_chain="10 vs 20" if conflict else "", confidence=0.9)

    def response(*rows):
        result = MagicMock()
        result.choices[0].message.content = json.dumps({"results": rows})
        return result

    def provider(*batches):
        fake = MagicMock()
        fake.chat.completions.create.side_effect = list(batches)
        return fake

    def run(*rows, **options):
        return mod.run_consistency_check(provider(response(*rows)), "m", **options)

    seed()
    return SimpleNamespace(mod=mod, seed=seed, index=index, kg=kg, raw=raw, row=row, run=run,
                           snapshots=tmp_path / ".runtime/consistency-snapshots",
                           main=mod.CONTRADICTIONS_FILE, provider=provider, response=response)
