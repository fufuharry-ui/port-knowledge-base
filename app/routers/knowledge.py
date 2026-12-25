"""
app/routers/knowledge.py — 知识图谱 / 本体 / Wiki 路由
GET  /api/v1/graph                   全局知识图谱
GET  /api/v1/graph/{doc_id}/relations 单文档关系
POST /api/v1/relate/{doc_id}         手动触发关系重算
GET  /api/v1/ontology                全局本体树
GET  /api/v1/wiki/index              Wiki 统计快照
"""

import yaml
from fastapi import APIRouter, Depends

from app.config import Settings, get_settings, checked_response, reject_legacy_write, verify_app_library_state
from app.schemas import (
    GraphResponse, GraphEdge, GraphNode,
    OntologyResponse, RelationsResponse, WikiIndexResponse,
)

router = APIRouter()


# ─── 内部工具 ─────────────────────────────────────────────────────────────────

def _load_yaml(path, default=None):
    if default is None:
        default = {}
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or default


# ─── GET /api/v1/graph ────────────────────────────────────────────────────────

@router.get("/graph")
async def get_graph(settings: Settings = Depends(get_settings)):
    """返回全局知识图谱（nodes + edges）"""
    snap = verify_app_library_state(settings.base_dir)
    if snap:
        return checked_response(settings, snap, snap.graph())
    kg = _load_yaml(settings.kg_file, {"edges": []})
    index = _load_yaml(settings.index_file, {"documents": []})

    id2title = {d["id"]: d.get("title", d["id"]) for d in index.get("documents", [])}

    edges = [
        GraphEdge(
            source=e.get("source", ""),
            target=e.get("target", ""),
            type=e.get("type", "same_topic"),
            confidence=e.get("confidence"),
        )
        for e in kg.get("edges", [])
    ]

    # 从 edges 中推导 nodes（去重）
    node_ids = {e.source for e in edges} | {e.target for e in edges}
    # 也从 index 中加入所有文档节点
    for d in index.get("documents", []):
        node_ids.add(d["id"])

    nodes = [
        GraphNode(id=nid, title=id2title.get(nid))
        for nid in sorted(node_ids)
    ]

    return checked_response(settings, snap, GraphResponse(nodes=nodes, edges=edges))


# ─── GET /api/v1/graph/{doc_id}/relations ─────────────────────────────────────

@router.get("/graph/{doc_id}/relations", response_model=RelationsResponse)
async def get_doc_relations(doc_id: str, settings: Settings = Depends(get_settings)):
    """返回单文档的关系列表（无关系文件时返回空列表）"""
    snap = verify_app_library_state(settings.base_dir)
    if snap:
        edges = [dict(e, target_doc_id=e["target"]) for e in snap.graph()["edges"] if e["source"] == doc_id]
        return checked_response(settings, snap, dict(doc_id=doc_id, relations=edges))
    rel_path = settings.relations_dir / f"{doc_id}.relations.yaml"
    if not rel_path.exists():
        return checked_response(settings, snap, RelationsResponse(doc_id=doc_id, relations=[]))

    data = _load_yaml(rel_path, {"relations": []})
    return checked_response(settings, snap, RelationsResponse(
        doc_id=doc_id,
        relations=data.get("relations", []),
    ))


# ─── POST /api/v1/relate/{doc_id} ────────────────────────────────────────────

@router.post("/relate/{doc_id}")
async def trigger_relate(doc_id: str, settings: Settings = Depends(get_settings)):
    reject_legacy_write(settings)


# ─── GET /api/v1/ontology ─────────────────────────────────────────────────────

@router.get("/ontology")
async def get_ontology(settings: Settings = Depends(get_settings)):
    """返回全局本体树"""
    snap = verify_app_library_state(settings.base_dir)
    if snap:
        return checked_response(settings, snap, {
            **snap.ontology, "last_updated": snap.ontology.get("last_updated"),
            "generation_id": snap.row["generation_id"],
        })
    data = _load_yaml(settings.global_ontology_file, {"ontology_tree": [], "total_nodes": 0})
    return checked_response(settings, snap, OntologyResponse(
        ontology_tree=data.get("ontology_tree", []),
        total_nodes=data.get("total_nodes", 0),
        last_updated=data.get("last_updated"),
    ))


# ─── GET /api/v1/wiki/index ───────────────────────────────────────────────────

@router.get("/wiki/index")
async def get_wiki_index(settings: Settings = Depends(get_settings)):
    """返回 wiki/index.yaml 统计快照（供前端仪表盘使用）"""
    snap = verify_app_library_state(settings.base_dir)
    if snap:
        return checked_response(settings, snap, snap.wiki_index())
    index = _load_yaml(settings.index_file, {"documents": []})
    documents = index.get("documents", [])
    return checked_response(settings, snap, WikiIndexResponse(
        total_docs=len(documents),
        documents=documents,
    ))
