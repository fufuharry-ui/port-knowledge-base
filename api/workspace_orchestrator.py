"""Read-only workspace. Each turn stays on the snapshot bound by recovery_gate."""
import asyncio
import contextvars
import json
import math
import os
import queue
import re
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import yaml
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sse_starlette.sse import EventSourceResponse

from api.publish_binding import PublishError
from api.publish_reader import active_snapshot, bound_stream
from scripts import search
from scripts.consistency import audit_context, load_contradictions, project_active_report
from scripts.model_errors import is_quota_error
from scripts.search import WorkspaceCancelled, _check_cancelled


@dataclass(frozen=True)
class WorkspaceDependencies:
    default_base: Path
    runtime_base_dir: Callable
    endpoint_runtime: Callable
    service_mode: Callable
    stream_failure: Callable
    load_index: Callable
    load_catalog: Callable
    graph_data: Callable
    load_ontology: Callable
    get_client: Callable
    layer1: Callable
    layer2: Callable
    answer: Callable


def _validate_doc_id(val):
    if (not isinstance(val, str) or not 1 <= len(val) <= 128 or val != val.strip()
            or ".." in val or re.search(r"[/\\\x00-\x1f\x7f-\x9f]", val)):
        raise ValueError("invalid_doc_id")
    return val


Version = Annotated[str, Field(pattern=r"^V[1-9]\d*$")]
Compile = Annotated[str, Field(pattern=r"^C[1-9]\d*$")]


class WorkspaceContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    doc_id: str | None = None
    doc_version_id: Version | None = None
    compile_id: Compile | None = None
    compare_doc_ids: list[str] = Field(default_factory=list, max_length=8)
    compare_versions: dict[str, Version] = Field(default_factory=dict, max_length=4)
    compare_compile_ids: dict[str, Compile] = Field(default_factory=dict, max_length=4)
    term: str | None = Field(default=None, max_length=120)
    mode_hint: Literal["auto", "direct", "qa", "compare"] = "auto"

    @model_validator(mode="after")
    def validate_targets(self):
        if self.doc_id is not None:
            _validate_doc_id(self.doc_id)
        elif self.doc_version_id or self.compile_id:
            raise ValueError("doc_id_required")
        ids = list(dict.fromkeys(_validate_doc_id(i) for i in self.compare_doc_ids))
        if len(ids) > 4 or not (self.compare_versions.keys() | self.compare_compile_ids.keys()) <= set(ids):
            raise ValueError("invalid_comparison")
        self.compare_doc_ids = ids
        return self


class WorkspaceTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str
    context: WorkspaceContext = Field(default_factory=WorkspaceContext)
    history: list[dict] = Field(default_factory=list)

    @field_validator("query")
    @classmethod
    def question(cls, value):
        if not 1 <= len(value.strip()) <= 4000:
            raise ValueError("invalid_query")
        return value.strip()

    @field_validator("history", mode="before")
    @classmethod
    def clean_history(cls, rows):
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError("invalid_history")
        valid, remaining = [], 4000
        for row in reversed(rows):
            if (not isinstance(row, dict) or row.get("role") not in ("user", "assistant")
                    or not isinstance(row.get("content"), str)):
                continue
            content = row["content"].strip()[:min(remaining, 500)]
            if content:
                valid.append(dict(role=row["role"], content=content))
                remaining -= len(content)
            if not remaining or len(valid) == 20:
                break
        return valid[::-1]


def _workspace_audit_base(request, runtime, default_base, *, runtime_base_dir=None):
    if runtime is not None:
        return (runtime_base_dir(runtime) if runtime_base_dir
                else getattr(runtime, "resolved_base", None) or default_base)
    return getattr(request.app.state, "base_dir", None) or default_base


def _string(value):
    return value if isinstance(value, str) else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _confidence(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def _id(value, prefix):
    return value if re.fullmatch(prefix + r"[1-9]\d*", _string(value) or "") else None


_STATES = ("not_run", "legacy_unverified", "corrupt_report", "no_candidates", "failed", "partial", "completed")
_DISK = ("unchanged", "confirmed", "replaced_unverified", "unreadable")


def _audit_summary(raw, projected):
    effective = projected.get("effective_contradictions")
    conflicts = projected.get("contradictions")
    state, archived = projected.get("run_status"), raw.get("run_status")
    disk = projected.get("disk_state")
    summary = dict(
        run_id=_string(projected.get("run_id")),
        run_status=state if state in _STATES else "corrupt_report",
        archived_run_status=archived if archived in _STATES else None,
        disk_state=disk if disk in _DISK else None,
        effective_conflicts_count=len(effective) if isinstance(effective, list) else None,
        last_updated=_string(projected.get("last_updated")),
    )
    for key in ("persisted", "publish_confirmed", "input_current"):
        value = projected.get(key)
        summary[key] = value if type(value) is bool else None
    for key in ("candidates_total", "candidates_checked", "judged_count", "failed_count",
                "pending_count", "total", "conflicts_count"):
        summary[key] = _count(projected.get(key))
    summary["clean_verified"] = (
        state == archived == "completed" and disk == "confirmed"
        and all(summary[k] is True for k in ("persisted", "publish_confirmed", "input_current"))
        and (summary["candidates_total"] or 0) > 0
        and summary["judged_count"] == summary["candidates_total"]
        and all(summary[k] == 0 for k in ("failed_count", "pending_count", "total", "conflicts_count"))
        and isinstance(conflicts, list) and not conflicts
        and isinstance(effective, list) and not effective
    )
    return summary


def _observe_audit(http_request, deps, snap):
    runtime = deps.endpoint_runtime(http_request)
    audit_base = _workspace_audit_base(http_request, runtime, deps.default_base,
                                       runtime_base_dir=deps.runtime_base_dir)
    with audit_context(base=audit_base):
        raw_report = load_contradictions()
        projected = raw_report if snap is None else project_active_report(raw_report, snap.base)
    return _audit_summary(raw_report, projected), projected


def _identity(snap):
    return dict(library_mode="v2_active" if snap is not None else "v1",
                generation_id=snap.row["generation_id"] if snap is not None else None)


def _ref(doc):
    return dict(doc_id=doc["id"], doc_version_id=_id(doc.get("doc_version_id"), "V"),
                compile_id=_id(doc.get("compile_id"), "C"))


def _source(doc):
    return dict(**_ref(doc), title=_string(doc.get("title")) or doc["id"])


def _public_doc(doc):
    return dict(**_source(doc), status=_string(doc.get("status")) or "unknown",
                searchable=doc["searchable"], ingested_at=_string(doc.get("ingested_at")),
                source_type=_string(doc.get("source_type")), char_count=_count(doc.get("char_count")))


def _catalog(deps, index, snap):
    searchable = {d["id"] for d in index["documents"]}
    docs = {}
    for doc in deps.load_catalog():
        try:
            key = _validate_doc_id(doc.get("id"))
        except ValueError:
            continue
        docs[key] = dict(doc, searchable=key in searchable if snap is None else doc["searchable"])
    return docs


def _overview(request, deps):
    snap = active_snapshot()
    runtime = deps.endpoint_runtime(request)
    docs = _catalog(deps, deps.load_index(), snap)
    recent = sorted(docs.values(), key=lambda d: _string(d.get("ingested_at")) or "", reverse=True)
    audit, _ = _observe_audit(request, deps, snap)
    return dict(**_identity(snap), total_docs=len(docs),
                searchable_doc_count=sum(d["searchable"] for d in recent),
                service_mode=deps.service_mode(request.app) if runtime is not None else "ready",
                write_busy=snap.busy if snap is not None and runtime is not None else None,
                recent_docs=[_public_doc(d) for d in recent[:6]], audit=audit)


def _notice(notices, code, doc_id=None):
    value = dict(code=code, doc_id=doc_id)
    if value not in notices:
        notices.append(value)


def _resolve(context, docs):
    notices = []

    def resolve(doc_id, version, compile_id):
        if not doc_id:
            return None
        doc = docs.get(doc_id)
        if doc is None:
            _notice(notices, "doc_missing", doc_id)
            return None
        if version and version != doc.get("doc_version_id"):
            _notice(notices, "version_changed", doc_id)
        if compile_id and compile_id != doc.get("compile_id"):
            _notice(notices, "compile_changed", doc_id)
        if not doc["searchable"]:
            _notice(notices, "doc_not_searchable", doc_id)
            return None
        return doc_id

    focus = resolve(context.doc_id, context.doc_version_id, context.compile_id)
    ids = [i for i in context.compare_doc_ids
           if resolve(i, context.compare_versions.get(i), context.compare_compile_ids.get(i))]
    return dict(doc_id=focus, term=(context.term or "").strip() or None,
                has_explicit_compare=bool(context.compare_doc_ids), explicit_compare_valid_ids=ids), notices


_COMPARE = re.compile(r"对比|比较|对照|异同|差异|差别|区别|不同点|共同点|compare|\bvs\b", re.I)
_DOC_KIND = r"(?:文档|文件|方案|报告|材料|规范|标准)"
_SINGLE_DOC = re.compile(rf"(?:这|该|本)(?:一?[份篇])?{_DOC_KIND}|本文|这[篇份](?:里|中)")
_MULTI_DOC = re.compile(
    r"(?:[两二三四五六七八九十多几各2-9]|[1-9]\d+)[篇份]|跨文档|横向|另[一1]?[篇份]"
    rf"|(?:不同|其他|其它|多个|各个){_DOC_KIND}"
    rf"|{_DOC_KIND}\s*(?:与|和|跟|及|、|相比于?)\s*(?:《|[^，。？！\s]{{0,16}}{_DOC_KIND})"
)
_DOC_LABEL = re.compile(rf"《[^《》]+》|[甲乙丙丁A-Za-z]{_DOC_KIND}|{_DOC_KIND}[甲乙丙丁A-Za-z]")
_DISAGREEMENT = re.compile(r"不一致|冲突|矛盾")
_ANALYSIS = re.compile(
    r"正文|原文|条款|内容|总结|概括|归纳|摘要|解读|分析|提炼|要求|规定|依据|如何|为什么|怎么|风险|要点|结论|建议|措施"
    r"|解释|实际应用|应用场景|本文档中|这份方案里"
)
_AUDIT = re.compile(r"稽核|一致性|冲突|矛盾")
_VERSION = re.compile(r"版本|版次|编译号|换版")
_PROFILE = re.compile(r"属性|元数据|标题|字数|摄入时间|上传时间|关联文档|相关文档|文档信息|编译状态|文档详情|来源类型")
_ENTITY = re.compile(r"上下游|上游|下游|邻居|关联实体|实体关系|关系图|关联关系|子图")
_TERM = re.compile(r"本体|定义|术语|含义")


def _route(req, resolved, notices):
    q, mode = req.query, req.context.mode_hint
    explicit = resolved["has_explicit_compare"]
    valid = resolved["explicit_compare_valid_ids"]
    focus = resolved["doc_id"]
    tool = ("audit_status_card" if _AUDIT.search(q) else
            "entity_subgraph" if _ENTITY.search(q) else
            "doc_version_timeline" if _VERSION.search(q) else
            "doc_profile_card" if _PROFILE.search(q) else
            "ontology_term_card" if _TERM.search(q) or (resolved["term"] and "是什么" in q) else None)
    if mode == "direct":
        return "L0", tool or ("ontology_term_card" if resolved["term"] else "doc_profile_card"), False
    if mode == "qa":
        return "L1", None, False
    if explicit:
        if len(valid) < 2:
            _notice(notices, "compare_target_invalid_or_insufficient")
        return ("L1" if len(valid) == 1 else "L2"), None, False
    # A comparison inside one document may mention two concepts, not two titles.
    multi = bool(_MULTI_DOC.search(q) or len(_DOC_LABEL.findall(q)) >= 2)
    comparison = bool(_COMPARE.search(q))
    internal = bool(_SINGLE_DOC.search(q) or (focus and re.search(r"正文|原文", q)))
    if (mode == "compare" or (multi and _DISAGREEMENT.search(q))
            or (not tool and re.search(r"横向|跨文档", q))
            or (comparison and (multi or not internal))):
        return "L2", None, False
    analysis = comparison or bool(_ANALYSIS.search(q))
    if focus and (analysis or not tool):
        return "L1", None, True
    if tool and not analysis:
        return "L0", tool, False
    return "L1", None, False


def _conflict_rows(rows):
    result = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or not all((_string(row.get(k)) or "").strip() for k in ("doc_a", "doc_b")):
            continue
        result.append(dict(doc_a=row["doc_a"], doc_b=row["doc_b"], confidence=_confidence(row.get("confidence")),
                           **{k: _string(row.get(k)) for k in ("conflict_point", "reasoning_chain", "detected_at")}))
        if len(result) == 50:
            break
    return result


def _versions(snap, doc_id):
    if snap is None:
        return []
    result = []
    for row in snap.versions(doc_id)["versions"][:50]:
        version = _id(row.get("doc_version_id"), "V")
        first = _id(row.get("first_generation_id"), "G")
        if (not version or not first or type(row.get("is_current")) is not bool
                or type(row.get("original_present")) is not bool):
            raise PublishError("snapshot_corrupt")
        result.append(dict(doc_version_id=version, first_generation_id=first,
                           compile_id=_id(row.get("compile_id"), "C"), title=_string(row.get("title")) or doc_id,
                           char_count=_count(row.get("char_count")), source_type=_string(row.get("source_type")),
                           ingested_at=_string(row.get("ingested_at")), is_current=row["is_current"],
                           original_present=row["original_present"],
                           approval_status=_string(row.get("approval_status")) or "unreviewed"))
    return result


def _relation(row):
    return dict(source=row["source"], target=row["target"],
                type=(_string(row.get("type")) or "").strip() or "relates_to",
                confidence=_confidence(row.get("confidence")))


def _profile(doc, docs, graph):
    by_doc, relations = {}, []
    for row in graph["edges"]:
        a, b = row.get("source"), row.get("target")
        if a == b or doc["id"] not in (a, b) or a not in docs or b not in docs:
            continue
        other = b if a == doc["id"] else a
        edge = _relation(row)
        if len(relations) < 60:
            relations.append(edge)
        if other not in by_doc and len(by_doc) >= 50:
            continue
        # Cap distinct types in first-seen order, but still accept stronger reverse edges.
        scores = by_doc.setdefault(other, {})
        kind, score = edge["type"], edge["confidence"]
        if kind not in scores and len(scores) >= 10:
            continue
        if scores.get(kind) is None or (score is not None and score > scores[kind]):
            scores[kind] = score
    related = []
    for other, scores in by_doc.items():
        labels = [dict(type=kind, confidence=score) for kind, score in scores.items()]
        primary = max(labels, key=lambda r: r["confidence"] if r["confidence"] is not None else -math.inf)
        related.append(dict(doc_id=other, title=_source(docs[other])["title"], **primary, relations=labels))
    return dict(doc=_public_doc(doc), related_docs=related, relations=relations)


def _terms(ontology):
    stack = list(ontology.get("ontology_tree") or [])
    result = {}
    while stack:
        row = stack.pop()
        if isinstance(row, dict) and row.get("term"):
            result[row["term"]] = row
            stack.extend(row.get("children") or [])
    return result


def _subgraph(term, rows):
    neighbors, edges = set(), []
    for row in rows:
        a, b = row.get("source"), row.get("target")
        if a == b or term not in (a, b) or not all((_string(t) or "").strip() for t in (a, b)):
            continue
        neighbors.add(b if a == term else a)
        doc_id = (_string(row.get("doc_id")) or "").strip() or None
        inferred = (not doc_id or row.get("provenance") in ("cross_doc_inferred", "inferred")
                    or row.get("edge_origin") == "inferred" or row.get("inferred") is True)
        edges.append(dict(**_relation(row), doc_id=doc_id,
                          edge_origin="inferred" if inferred else "extracted_with_doc"))
    shown = sorted(neighbors)[:40]
    allowed = set(shown) | {term}
    edges.sort(key=lambda e: (e["source"], e["target"], e["type"], e["doc_id"] or ""))
    visible = [e for e in edges if e["source"] in allowed and e["target"] in allowed][:60]
    return dict(term=term, neighbors=shown, edges=visible, total_neighbors=len(neighbors), total_edges=len(edges))


def _component(kind, data, snap):
    if kind == "audit_status_card":
        trust = "audit_store_projection"
    elif snap is None:
        trust = "v1_compat"
    elif kind == "entity_subgraph":
        trust = ("inferred_relation" if any(e["edge_origin"] == "inferred" for e in data["edges"])
                 else "compiled_artifact")
    else:
        trust = {"doc_profile_card": "snapshot_derived", "doc_version_timeline": "snapshot_fact",
                 "ontology_term_card": "compiled_artifact", "doc_comparison_matrix": "snapshot_derived"}[kind]
    return dict(type="component", component=kind, trust=trust, data=data)


def _direct(kind, req, resolved, docs, http_request, deps, snap):
    doc_id = resolved["doc_id"]
    term = resolved["term"]
    if req.context.doc_id and not doc_id:
        return None
    if kind == "audit_status_card":
        audit, report = _observe_audit(http_request, deps, snap)
        data = dict(summary=audit, contradictions=_conflict_rows(report.get("contradictions")),
                    effective_contradictions=_conflict_rows(report.get("effective_contradictions")))
    elif kind in ("doc_profile_card", "doc_version_timeline"):
        if not doc_id:
            return None
        if kind == "doc_version_timeline":
            data = dict(doc=_public_doc(docs[doc_id]), versions=_versions(snap, doc_id))
        else:
            graph = snap.graph() if snap is not None else asyncio.run(deps.graph_data())
            data = _profile(docs[doc_id], docs, graph)
    else:
        ontology = deps.load_ontology()
        terms = _terms(ontology)
        rows = ontology.get("entity_relations", [])
        if not term:
            names = set(terms)
            if kind == "entity_subgraph":
                names.update(e.get(k) for e in rows for k in ("source", "target"))
            term = max((t for t in names if t and t in req.query), key=lambda t: (len(t), t), default=None)
        if not term:
            return None
        if kind == "entity_subgraph":
            data = _subgraph(term, rows)
            if not data["edges"] and term not in terms:
                return None
        else:
            node = terms.get(term)
            if not node:
                return None
            data = dict(term=term, parent=_string(node.get("parent")), definition=_string(node.get("definition")),
                        children=[n["term"] for n in node.get("children") or [] if n.get("term")][:40])
    return _component(kind, data, snap)


def _matrix(top, used, docs, snap):
    ids = {d["id"] for d in used}
    data = dict(analysis_mode="full_comparison" if len(ids) >= 2 else "metadata_only_single_evidence",
                docs=[dict(**_public_doc(docs[d["id"]]),
                           analysis_inclusion="included" if d["id"] in ids else "excluded") for d in top],
                included_refs=[_ref(docs[d["id"]]) for d in used])
    return _component("doc_comparison_matrix", data, snap)


def _has_readable_body(doc):
    try:
        text = search.load_full_text(doc["id"])
        return isinstance(text, str) and bool(text.strip())
    except (OSError, KeyError, UnicodeError, yaml.YAMLError):
        if active_snapshot() is not None:
            raise PublishError("snapshot_corrupt") from None
        return False


def _select(req, index, deps, focus, comparing, cancel_event):
    ontology = deps.load_ontology()
    candidates = deps.layer1(req.query, index, top_k=20, ontology=ontology, history=req.history,
                             cancel_event=cancel_event)
    _check_cancelled(cancel_event)
    if focus:
        candidates = [focus] + [d for d in candidates if d["id"] != focus["id"]]
    if not candidates:
        return [], None
    _check_cancelled(cancel_event)
    client = deps.get_client()
    limit = 4 if comparing else 5
    try:
        ranked = deps.layer2(req.query, candidates, client, os.getenv("SEARCH_MODEL", "gpt-4o"),
                             top_k=limit, history=req.history, cancel_event=cancel_event)
    except (PublishError, WorkspaceCancelled):
        raise
    except Exception as exc:
        _check_cancelled(cancel_event)
        if is_quota_error(exc):
            raise
        ranked = []
    _check_cancelled(cancel_event)
    if not ranked:
        ranked = search.select_layer2_fallback(candidates, req.query, req.history, limit=3, ontology=ontology)
    if focus:
        ranked = [focus] + [d for d in ranked if d["id"] != focus["id"]]
    return ranked[:limit], client


def _turn_events(req, http_request, deps, snap, cancel_event):
    _check_cancelled(cancel_event)
    index = deps.load_index()
    docs = _catalog(deps, index, snap)
    indexed = {d["id"]: d for d in index["documents"] if d["id"] in docs and docs[d["id"]]["searchable"]}
    resolved, notices = _resolve(req.context, docs)
    level, tool, single = _route(req, resolved, notices)
    route = dict(type="route", level=level, resolved_context=resolved, notices=notices, single_doc_focus=single)
    explicit = resolved["has_explicit_compare"] and req.context.mode_hint in ("auto", "compare")
    focus = indexed.get(resolved["doc_id"])
    top, client = [], None
    if tool:
        yield route
        card = _direct(tool, req, resolved, docs, http_request, deps, snap)
        if card:
            yield card
        else:
            yield dict(type="delta", text="未找到可查证的目标，请核对文档或术语。", trust="direct_tool")
        yield dict(type="source", evidence_status="direct_tool", sources=[])
        return
    if explicit:
        top = [indexed[i] for i in resolved["explicit_compare_valid_ids"]]
        if len(top) == 1 and not _has_readable_body(top[0]):
            _notice(notices, "focus_doc_body_unavailable", top[0]["id"])
            top = []
    elif single:
        if _has_readable_body(focus):
            top = [focus]
            index = dict(index, documents=top)
        else:
            _notice(notices, "focus_doc_body_unavailable", focus["id"])
    else:
        top, client = _select(req, dict(index, documents=list(indexed.values())), deps,
                              focus if level == "L2" else None, level == "L2", cancel_event)
        if level == "L2" and len(top) < 2:
            _notice(notices, "compare_target_invalid_or_insufficient")
            if top:
                route["level"] = level = "L1"
    _check_cancelled(cancel_event)
    built = search._build_layer3_context_detailed(req.query, top, index, history=req.history,
                                                   require_nonempty_text=True) if top else None
    used = built[2] if built else []
    if single and (len(used) != 1 or used[0]["id"] != focus["id"]):
        _notice(notices, "focus_doc_body_unavailable", focus["id"])
        used = []
    yield route
    if not used:
        yield dict(type="source", evidence_status="no_candidates", sources=[])
        return
    yield dict(type="thought", step=1, message=f"已核对 {len(used)} 篇正文，正在生成回答")
    _check_cancelled(cancel_event)
    _, report = _observe_audit(http_request, deps, snap)
    stream_status, chunks = {}, []
    _check_cancelled(cancel_event)
    answer = deps.answer(
        req.query, top, client if client is not None else deps.get_client(), os.getenv("SEARCH_MODEL", "gpt-4o"),
        index, history=req.history, contradictions=report.get("effective_contradictions") or [],
        prepared_context=built, include_sources=False, suppress_empty_sources=True,
        status_out=stream_status, cancel_event=cancel_event, retry_after_first_token=False,
    )
    try:
        for token in answer:
            _check_cancelled(cancel_event)
            if token:
                chunks.append(token)
                yield dict(type="delta", text=token, trust="llm_analysis")
    finally:
        if hasattr(answer, "close"):
            # An adapter's cleanup error must not mask a pending corruption signal.
            pending_error = sys.exc_info()[1]
            try:
                answer.close()
            except Exception as close_error:
                if pending_error is None or (isinstance(close_error, PublishError)
                                             and not isinstance(pending_error, PublishError)):
                    raise
    _check_cancelled(cancel_event)
    status = stream_status.get("evidence_status") or search.classify_answer_evidence("".join(chunks), used)
    evidence = status in ("supported", "insufficient_evidence")
    if evidence and level == "L2":
        yield _matrix(top, used, docs, snap)
    yield dict(type="source", evidence_status=status,
               sources=[_source(docs[d["id"]]) for d in used] if evidence else [])


_WORKER_EXIT = object()


def _put_cancel_safe(q, item, cancel_event):
    while not cancel_event.is_set():
        try:
            q.put(item, timeout=0.1)
            return True
        except queue.Full:
            continue
    return False


def _queue_get_poll(q, timeout):
    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        return None


def _worker(req, http_request, deps, snap, q, cancel_event):
    active_gen = None
    failure_message = "工作台查询失败"

    def send(frame):
        if not _put_cancel_safe(q, (frame["type"], frame), cancel_event):
            raise WorkspaceCancelled()

    def fail(exc):
        message = deps.stream_failure(http_request, snap, exc, failure_message)
        if not cancel_event.is_set():
            _put_cancel_safe(q, ("error", dict(type="error", message=message)), cancel_event)
            _put_cancel_safe(q, ("done", dict(type="done", completed=False)), cancel_event)

    try:
        active_gen = _turn_events(req, http_request, deps, snap, cancel_event)
        for frame in active_gen:
            send(frame)
        send(dict(type="done", completed=True))
    except PublishError as exc:
        fail(exc)
    except WorkspaceCancelled:
        return
    except Exception as exc:
        if not cancel_event.is_set():
            fail(exc)
    finally:
        try:
            if active_gen is not None:
                active_gen.close()
        except Exception:
            pass
        finally:
            _put_cancel_safe(q, (_WORKER_EXIT, None), cancel_event)


def _sse(frame):
    return {"data": json.dumps(frame, ensure_ascii=False, allow_nan=False)}


async def _stream(req, http_request, deps, snap):
    q, cancel_event = queue.Queue(maxsize=32), threading.Event()
    try:
        yield _sse(dict(type="meta", protocol="workspace_stream_v1", turn_id=uuid.uuid4().hex,
                        **_identity(snap)))
        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(_worker, req, http_request, deps, snap, q, cancel_event),
                         daemon=True).start()
        while not cancel_event.is_set():
            item = await asyncio.to_thread(_queue_get_poll, q, 0.1)
            if item is None:
                continue
            kind, frame = item
            if kind is _WORKER_EXIT:
                break
            yield _sse(frame)
    finally:
        cancel_event.set()
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break


def register_workspace(app: FastAPI, dependencies: Callable):
    @app.get("/api/v1/workspace/overview")
    def workspace_overview(request: Request):
        deps = dependencies()
        try:
            return _overview(request, deps)
        except PublishError as exc:
            deps.stream_failure(request, active_snapshot(), exc, "无法读取工作台")
            raise HTTPException(503, detail={"code": "recovery_required"}) from None

    @app.post("/api/v1/workspace/turn")
    async def workspace_turn(body: WorkspaceTurnRequest, request: Request):
        snap = active_snapshot()
        return EventSourceResponse(bound_stream(_stream(body, request, dependencies(), snap), snap))
