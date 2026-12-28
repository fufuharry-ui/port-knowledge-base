"""
doc_admin.py — 文档管理操作(Big-Loop #10)

提供知识库的**维护**能力(此前只能追加,无法删除/重编译):
  - remove_doc(doc_id):删除文档的全部产物 + 清理 index/KG/entity_relations 引用
  - recompile_doc(doc_id):重置状态为 raw,触发重编译(供 error 文档重试)

与 ingest.py 互补:ingest 负责摄入,doc_admin 负责管理(删除/重试)。
独立模块,不改四个核心引擎的内部(守护栏)。
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

# 路径常量(测试通过 monkeypatch 隔离)
BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DIR = BASE_DIR / "raw"
WIKI_DIR = BASE_DIR / "wiki"
INDEX_FILE = WIKI_DIR / "index.yaml"
META_DIR = BASE_DIR / "meta"

#: raw meta 中的活动编译 job 绑定字段;进入 compiling 时由
#: bind_doc_compile_job 写入,任何终态写入都必须全部清除。
#: 与 api.compile_transactions.META_ACTIVE_JOB_FIELDS 保持一致。
ACTIVE_JOB_FIELDS = ("compile_job_id", "compile_started_at", "compile_deadline")


def _guard(fn):
    from functools import wraps
    from inspect import signature
    params = signature(fn)

    @wraps(fn)
    def write(*args, **kwargs):
        if not __package__:
            import sys
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from api.publish_binding import legacy_write
        bound = params.bind(*args, **kwargs).arguments
        binding = (bound["doc_id"], bound["job_id"]) if "job_id" in bound else None
        with legacy_write(bound.get("base_dir") or BASE_DIR, binding=binding):
            return fn(*args, **kwargs)
    return write


def edges_excluding_doc(edges, doc_id: str):
    """从边列表移除涉及 doc_id 的边(纯函数,删除时清理图用)。

    匹配规则:
      - 文档级边(source/target 任一 == doc_id)→ 移除
      - 实体关系边(doc_id 字段 == doc_id)→ 移除
    """
    if not edges:
        return []
    out = []
    for e in edges:
        if not isinstance(e, dict):
            continue
        # 实体关系边:按 doc_id 字段
        if e.get("doc_id") == doc_id:
            continue
        # 文档级边:按 source/target
        if e.get("source") == doc_id or e.get("target") == doc_id:
            continue
        out.append(e)
    return out


def kg_edges_excluding_doc(edges, doc_id):
    return [e for e in edges if e.get("source") != doc_id and e.get("target") != doc_id]


def entity_edges_excluding_doc(edges, doc_id):
    return [e for e in edges if e.get("doc_id") != doc_id]


def _load_yaml_strict(path: Path) -> tuple[bool, Any]:
    try:
        path.lstat()
    except FileNotFoundError:
        return False, None
    text = path.read_text(encoding="utf-8")
    return True, yaml.safe_load(text) if text.strip() else {}


def _mapping_file(path: Path) -> tuple[bool, dict]:
    exists, data = _load_yaml_strict(path)
    if exists and not isinstance(data, dict):
        raise ValueError(f"invalid mapping: {path.name}")
    return exists, data if exists else {}


def _rows(data, key):
    rows = data.get(key, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"invalid {key}")
    return rows


def _peers(own: Path, suffix: str):
    # iterdir 将目录读取错误上抛，不能把读取失败当作没有其它文档。
    try:
        entries = sorted(own.parent.iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        if path != own and path.match("*" + suffix):
            yield path


def _relation_updates(own: Path, doc_id: str):
    suffix = ".relations.yaml"
    updates = []
    for path in _peers(own, suffix):
        expected = path.name[:-len(suffix)]
        try:
            exists, data = _mapping_file(path)
        except (OSError, yaml.YAMLError, RecursionError) as exc:
            raise ValueError(f"unreadable peer: {path.name}") from exc
        if (not exists or not expected or expected != expected.strip()
                or data.get("doc_id") != expected or "relations" not in data):
            raise ValueError(f"invalid peer: {path.name}")
        relations = _rows(data, "relations")
        for row in relations:
            target = row.get("target_doc_id")
            if not isinstance(target, str) or not target.strip():
                raise ValueError(f"invalid peer target: {path.name}")
        remaining = [row for row in relations if row["target_doc_id"] != doc_id]
        if len(remaining) != len(relations):
            data["relations"] = remaining
            updates.append((path, data))
    return updates


def _original_identity(path: Path):
    from api.runtime_guard import redirected

    try:
        if redirected(path.parent) or redirected(path):
            return None
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        # 散列计算期间也可能被替换或新增硬链接。
        current = path.lstat()
        if (redirected(path.parent) or redirected(path) or not os.path.samestat(info, current)
                or current.st_nlink != 1 or not stat.S_ISREG(current.st_mode)):
            return None
        return (info.st_dev, info.st_ino), digest
    except OSError:
        return None


def _original_candidate(meta_path, doc_id, meta, cleaned):
    def preserve(reason):
        cleaned["original_preserved_reason"] = reason
        return None

    if meta.get("id") != doc_id:
        return preserve("unverified_owner")
    source = meta.get("source_original")
    if not isinstance(source, str):
        return preserve("invalid_source")
    folder, _, name = source.replace("\\", "/").partition("/")
    if folder != "originals" or not name or name == "." or ".." in name or re.search(r"[/:\x00]", name):
        return preserve("invalid_source")
    digest = meta.get("file_hash")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        return preserve("invalid_hash")
    base = meta_path.parent.parent
    path = base / "originals" / name
    identity = _original_identity(path)
    if identity is None or identity[1] != digest:
        return preserve("unsafe_or_mismatched_original")
    try:
        for peer in _peers(meta_path, ".meta.yaml"):
            exists, data = _mapping_file(peer)
            other = data.get("source_original", "")
            if not exists or not isinstance(other, str):
                return preserve("peer_meta_unreadable")
            normalized = os.path.normpath(base / other.replace("\\", "/"))
            if os.path.normcase(normalized) == os.path.normcase(os.path.normpath(path)):
                return preserve("shared_original")
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        return preserve("peer_meta_unreadable")
    return path, identity[0], digest


def _peer_terms(data):
    terms, seen = set(), set()
    stack = [data]
    while stack:
        item = stack.pop()
        if not isinstance(item, (list, dict)) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, list):
            stack.extend(item)
        else:
            for key in ("term", "parent", "grandparent"):
                if isinstance(item.get(key), str):
                    terms.add(item[key])
            stack.extend(item.values())
    return terms


def _prune_tree(tree, removable):
    """只在无剩余子节点时移除节点。循环和共享子树无法证明唯一父链。"""
    seen = set()
    removed = kept = 0

    def visit(nodes):
        nonlocal removed, kept
        if not isinstance(nodes, list):
            raise ValueError("invalid ontology children")
        remaining = []
        for node in nodes:
            if not isinstance(node, dict) or id(node) in seen:
                raise ValueError("invalid or repeated ontology node")
            seen.add(id(node))
            children = node.get("children", [])
            visit(children)
            if not children and node.get("term") in removable:
                removed += 1
            else:
                kept += 1
                remaining.append(node)
        nodes[:] = remaining

    visit(tree)
    return removed, kept


def _ontology_update(own, meta, documents, edges, cleaned):
    proven = meta.get("ontology_added_terms")
    if not isinstance(proven, list) or not proven or not all(isinstance(t, str) and t.strip() for t in proven):
        return None
    path = own.with_name("global_ontology.yaml")
    exists, data = _mapping_file(path)
    if not exists:
        return None
    tree = data.get("ontology_tree")
    if not isinstance(tree, list):
        raise ValueError("invalid ontology_tree")
    protected = set()
    try:
        for peer in _peers(own, ".ontology.yaml"):
            exists, other = _mapping_file(peer)
            if not exists:
                raise ValueError("missing peer ontology")
            protected.update(_peer_terms(other))
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        cleaned["ontology_prune_skipped"] = "peer_ontology_unreadable"
        return None
    for doc in documents:
        terms = doc.get("ontology_terms", [])
        if not isinstance(terms, list) or not all(isinstance(term, str) for term in terms):
            cleaned["ontology_prune_skipped"] = "invalid_index_terms"
            return None
        protected.update(terms)
    for edge in edges:
        protected.update(edge[k] for k in ("source", "target") if isinstance(edge.get(k), str))
    removed, kept = _prune_tree(tree, set(proven) - protected)
    if removed:
        cleaned["ontology_nodes_removed"] = removed
        data["total_nodes"] = kept
        data["last_updated"] = datetime.now(timezone(timedelta(hours=8))).isoformat()
        return path, data
    return None


@_guard
def remove_doc(doc_id: str, base_dir: Path | None = None) -> dict:
    """先验证全部共享引用，再落盘。最后移除索引和元数据，保留失败重试入口。"""
    if (not isinstance(doc_id, str) or not doc_id.strip() or doc_id != doc_id.strip()
            or ".." in doc_id or re.search(r"[/\\:\x00-\x1f\x7f-\x9f]", doc_id)):
        raise ValueError("invalid doc_id")
    base = Path(base_dir) if base_dir is not None else BASE_DIR
    raw, wiki = base / "raw", base / "wiki"
    own_ontology = base / "meta" / "ontology" / f"{doc_id}.ontology.yaml"
    own_relations = base / "meta" / "relations" / f"{doc_id}.relations.yaml"
    index_path, meta_path = wiki / "index.yaml", raw / f"{doc_id}.meta.yaml"

    # 阶段一：只读预检，构造共享文件的新内容。
    _, index = _mapping_file(index_path)
    documents = _rows(index, "documents")
    remaining = [d for d in documents if d.get("id") != doc_id]
    in_index = len(remaining) != len(documents)
    has_meta, meta = _mapping_file(meta_path)
    if not in_index and not has_meta:
        return {"doc_id": doc_id, "removed": False, "reason": "not found"}

    cleaned = {}
    updates = []

    def plan_edges(path, exclude, key):
        _, graph = _mapping_file(path)
        edges = _rows(graph, "edges")
        filtered = exclude(edges, doc_id)
        if len(filtered) != len(edges):
            cleaned[key] = len(edges) - len(filtered)
            graph["edges"] = filtered
            updates.append((path, graph))
        return filtered

    plan_edges(own_relations.with_name("knowledge_graph.yaml"), kg_edges_excluding_doc, "kg_edges_removed")
    entity_edges = plan_edges(own_ontology.with_name("entity_relations.yaml"),
                              entity_edges_excluding_doc, "entity_edges_removed")
    updates.extend(_relation_updates(own_relations, doc_id))
    original = _original_candidate(meta_path, doc_id, meta, cleaned)
    ontology = _ontology_update(own_ontology, meta, remaining, entity_edges, cleaned)
    if ontology:
        updates.append(ontology)

    # 阶段二：共享文件 → 私有产物 → 原件 → 索引 → 元数据。
    for path, data in updates:
        _atomic_yaml_dump(path, data)
    for path in (wiki / f"{doc_id}.summary.yaml", own_ontology, own_relations, raw / f"{doc_id}.txt"):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    if original:
        path, file_id, digest = original
        if _original_identity(path) == (file_id, digest):
            path.unlink()
            cleaned["original_removed"] = True
        else:
            cleaned["original_preserved_reason"] = "changed_before_unlink"
    if in_index:
        index["documents"] = remaining
        _atomic_yaml_dump(index_path, index)
        cleaned["index_removed"] = len(documents) - len(remaining)
    if has_meta:
        meta_path.unlink()
    return {"doc_id": doc_id, "removed": True, "cleaned_refs": cleaned}


def _raw_dir(base_dir: Path | None = None) -> Path:
    return Path(base_dir) / "raw" if base_dir is not None else RAW_DIR


def _atomic_yaml_dump(path: Path, data: dict) -> None:
    """同目录临时文件写入 + fsync + 原子替换,避免半成品 meta.yaml。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            yaml.dump(data, handle, allow_unicode=True, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def read_doc_meta(doc_id: str, base_dir: Path | None = None) -> dict | None:
    """读取 raw/{doc_id}.meta.yaml;不存在返回 None。"""
    path = _raw_dir(base_dir) / f"{doc_id}.meta.yaml"
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


@_guard
def prepare_doc_compile(doc_id: str, base_dir: Path | None = None) -> dict:
    """编译前置:原子地把状态置为 compiling 并清除旧错误字段。

    返回:
      - {doc_id, prepared: True}
      - {doc_id, prepared: False, reason: "meta_not_found"}
      - {doc_id, prepared: False, reason: "compile_in_progress"}
    """
    path = _raw_dir(base_dir) / f"{doc_id}.meta.yaml"
    meta = read_doc_meta(doc_id, base_dir)
    if meta is None:
        return {"doc_id": doc_id, "prepared": False, "reason": "meta_not_found"}
    if meta.get("status") == "compiling":
        return {"doc_id": doc_id, "prepared": False, "reason": "compile_in_progress"}
    meta["status"] = "compiling"
    meta.pop("error_code", None)
    meta.pop("error_message", None)
    _atomic_yaml_dump(path, meta)
    return {"doc_id": doc_id, "prepared": True}


@_guard
def bind_doc_compile_job(
    doc_id: str,
    job_id: str,
    started_at: str,
    deadline: str,
    *,
    base_dir: Path | None = None,
) -> bool:
    """原子地把文档绑定到编译事务: status=compiling + 三个活动 job 字段。

    同时清除陈旧错误字段。meta 不存在或已处于 compiling 时拒绝,
    返回 False 且不写入任何内容。
    """
    path = _raw_dir(base_dir) / f"{doc_id}.meta.yaml"
    meta = read_doc_meta(doc_id, base_dir)
    if meta is None or meta.get("status") == "compiling":
        return False
    meta["status"] = "compiling"
    meta["compile_job_id"] = job_id
    meta["compile_started_at"] = started_at
    meta["compile_deadline"] = deadline
    meta.pop("error_code", None)
    meta.pop("error_message", None)
    _atomic_yaml_dump(path, meta)
    return True


@_guard
def clear_doc_compile_job(doc_id: str, *, base_dir: Path | None = None) -> bool:
    """原子地剥离全部活动 job 字段;不改变文档状态。meta 不存在返回 False。"""
    path = _raw_dir(base_dir) / f"{doc_id}.meta.yaml"
    meta = read_doc_meta(doc_id, base_dir)
    if meta is None:
        return False
    for field in ACTIVE_JOB_FIELDS:
        meta.pop(field, None)
    _atomic_yaml_dump(path, meta)
    return True


@_guard
def write_doc_compile_result(
    doc_id: str,
    status: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
    ontology_added_terms: list[str] | None = None,
    base_dir: Path | None = None,
) -> bool:
    """写入编译终态(compiled/error),原子发布。

    error 时记录 error_code/error_message(缺省给通用值);
    compiled 时清除错误字段。两种终态都必须清除全部活动 job 字段。
    meta 不存在返回 False。
    """
    if status not in {"compiled", "error"}:
        raise ValueError(f"unsupported terminal compile status: {status}")
    path = _raw_dir(base_dir) / f"{doc_id}.meta.yaml"
    meta = read_doc_meta(doc_id, base_dir)
    if meta is None:
        return False
    meta["status"] = status
    if status == "error":
        meta["error_code"] = error_code or "compile_failed"
        meta["error_message"] = error_message or "编译失败"
    else:
        if ontology_added_terms is not None:
            meta["ontology_added_terms"] = list(ontology_added_terms)
        meta.pop("error_code", None)
        meta.pop("error_message", None)
    for field in ACTIVE_JOB_FIELDS:
        meta.pop(field, None)
    _atomic_yaml_dump(path, meta)
    return True


@_guard
def recompile_doc(doc_id: str) -> dict:
    """重置文档状态并准备重编译(供 error 文档重试)。

    委托 prepare_doc_compile():状态原子置为 compiling 并清除旧错误,
    交由调用方(端点)触发 compile.py。返回 {doc_id, reset: bool[, reason]},
    保持既有返回键以兼容调用方。
    """
    result = prepare_doc_compile(doc_id)
    return {
        "doc_id": doc_id,
        "reset": result.get("prepared", False),
        **({"reason": result["reason"]} if result.get("reason") else {}),
    }
