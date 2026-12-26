"""
consistency.py — 跨文档一致性推理(Big-Loop #3)

职责:从知识库内检出对同一事实的冲突论断,并给出推理链。
与 relate.py 的区别:relate 是"关联"(谁和谁有关),
consistency 是"稽核"(谁和谁矛盾)。混入会膨胀 relate 的测试面,
故独立模块(ADR-8)。

分层:
  - 纯逻辑:find_contradiction_candidates(kg_edges, entity_relations)
            无文件 IO、无 LLM,可隔离单测(ADR-9)。
  - 批量判定:校验每一文档对的证据、判定与错误状态。
  - 发布:运行档案、主报告、确认文件依次写入，读时校验身份和输入时效。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import CancelledError
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Callable, Iterable
from uuid import uuid4

import yaml

from api.durable_fs import durable_write_bytes, durable_write_yaml, fsync_parent_directory
from scripts.model_errors import is_quota_error

# ── 路径常量(测试通过 monkeypatch 隔离) ───────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent
META_DIR = BASE_DIR / "meta"
WIKI_DIR = BASE_DIR / "wiki"
RAW_DIR = BASE_DIR / "raw"
INDEX_FILE = WIKI_DIR / "index.yaml"
CONSISTENCY_DIR = META_DIR / "consistency"
CONTRADICTIONS_FILE = CONSISTENCY_DIR / "contradictions.yaml"

TZ_CST = timezone(timedelta(hours=8))

# 候选对生成阈值
STRONG_RELATION_TYPES = {"same_topic", "supplements"}  # 文档级强关联 → 矛盾候选
MIN_CONFIDENCE = 0.70  # 低于此置信度的 same_topic/supplements 视为弱关联,不纳入


def find_contradiction_candidates(
    kg_edges: Iterable[dict] | None,
    entity_relations: Iterable[dict] | None,
) -> list[tuple[str, str]]:
    """从文档级关系 + 共享实体术语,推导矛盾检测候选对(纯函数,ADR-9)。

    两个来源:
      1. KG 中 same_topic/supplements 边(confidence >= MIN_CONFIDENCE):
         两文档被判定为同主题/互补 → 可能对同一事实有不同论断。
      2. 共享实体术语:两文档都声明了相同的实体关系
         (entity_relations 中 source+target 术语相同,方向无关):
         说明二者都论及同一实体对 → 候选。

    参数:
      kg_edges: knowledge_graph.yaml 的 edges 列表
                (含 source/target/doc_id? /type/confidence)。
      entity_relations: entity_relations.yaml 的 edges 列表
                        (含 source/target【术语】/doc_id/type/confidence)。

    返回: 去重后的 (doc_a, doc_b) 元组列表,每对内部按字典序排序。
    """
    if not kg_edges and not entity_relations:
        return []

    pairs: set[frozenset[str]] = set()

    # ── 来源 1:文档级强关联边 ──
    for edge in (kg_edges or []):
        etype = edge.get("type")
        if etype not in STRONG_RELATION_TYPES:
            continue
        conf = edge.get("confidence", 1.0)
        if conf is not None and conf < MIN_CONFIDENCE:
            continue
        src = edge.get("source")
        tgt = edge.get("target")
        if src and tgt and src != tgt:
            pairs.add(frozenset({src, tgt}))

    # ── 来源 2:共享实体术语对 ──
    # 按 (术语对,归一化) 分组 → 收集声明该术语对的文档集合
    term_pair_docs: dict[frozenset[str], set[str]] = {}
    for er in (entity_relations or []):
        doc_id = er.get("doc_id")
        s = er.get("source")
        t = er.get("target")
        if not doc_id or not s or not t or s == t:
            continue
        key = frozenset({s, t})
        term_pair_docs.setdefault(key, set()).add(doc_id)

    for docs in term_pair_docs.values():
        if len(docs) < 2:
            continue
        doc_list = sorted(docs)
        for i in range(len(doc_list)):
            for j in range(i + 1, len(doc_list)):
                pairs.add(frozenset({doc_list[i], doc_list[j]}))

    # frozenset → 排序后的元组(确定性输出,便于断言)
    result: list[tuple[str, str]] = []
    for p in pairs:
        if len(p) == 2:
            a, b = sorted(p)
            result.append((a, b))
    result.sort()
    return result


# ── LLM 判定(下面是 C-2 的实现,需 mock client) ─────────────────────

CONTRADICTION_SYSTEM = """你是知识库一致性稽核员。给定两份文档的摘要与原文片段,
判断二者是否对【同一事实/指标/论断】给出冲突结论。

冲突的判定标准(严格):
- 两文档论及同一事实(如"远控端到端延迟要求""岸桥单机台时效率")。
- 对该事实给出不一致的数值/结论/规范(版本迭代导致的差异也算,需标注)。
- 单纯的详略互补、视角不同(一个讲网络一个讲机械)不算冲突。

输出严格 JSON:
{
  "has_conflict": true|false,
  "conflict_point": "冲突的具体事实点(无冲突则空串)",
  "reasoning_chain": "推理链:文档A说X,文档B说Y,冲突点=...(无冲突则空串)",
  "confidence": 0.0-1.0
}
只输出 JSON,不要其他文字。"""


def detect_contradiction(
    doc_a_id: str,
    doc_b_id: str,
    client,
    model: str,
    *,
    index: dict | None = None,
    raw_dir: Path | None = None,
) -> dict | None:
    """LLM 判定两文档是否矛盾。

    读取两文档的 abstract_short(优先) + 原文片段(截断),送 LLM 判定。
    返回 dict(has_conflict/conflict_point/reasoning_chain/confidence),
    或 None(任一文档缺失 / LLM 不可用)。
    """
    idx = index if index is not None else _load_index()
    rdir = raw_dir if raw_dir is not None else RAW_DIR

    docs_by_id = {d.get("id"): d for d in idx.get("documents", [])}
    da = docs_by_id.get(doc_a_id)
    db = docs_by_id.get(doc_b_id)
    if not da or not db:
        return None

    try:
        text_a = _doc_evidence(da, rdir)["excerpt"]
        text_b = _doc_evidence(db, rdir)["excerpt"]
    except (OSError, ValueError):
        return None

    if client is None:
        return None

    prompt = (
        f"【文档A】{da.get('title', doc_a_id)} (id={doc_a_id})\n"
        f"{text_a}\n\n"
        f"【文档B】{db.get('title', doc_b_id)} (id={doc_b_id})\n"
        f"{text_b}\n\n"
        f"请按系统指令判定两文档是否存在事实性冲突。"
    )

    try:
        resp = client.chat.completions.create(
            model=model, timeout=60,
            messages=[
                {"role": "system", "content": CONTRADICTION_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        content = resp.choices[0].message.content
    except Exception:
        return None

    return _parse_contradiction_json(content)


# ─── 批量化稽核(Loop #9,解决规模化瓶颈)──────────────────────────────────────

BATCH_CONTRADICTION_SYSTEM = """你是知识库一致性稽核员。给定若干文档对的摘要与原文片段,
逐对判断每对是否对【同一事实/指标/论断】给出冲突结论。

冲突判定标准(严格,同单对版):
- 两文档论及同一事实,且对该事实给出不一致的数值/结论/规范。
- 单纯详略互补、视角不同,不算冲突。

输出严格 JSON,results 数组,顺序与输入对一致:
{
  "results": [
    {"doc_a": "...", "doc_b": "...", "has_conflict": true|false,
     "conflict_point": "冲突点(无则空串)", "reasoning_chain": "推理链(无则空串)",
     "confidence": 0.0-1.0}
  ]
}
只输出 JSON。"""


JUDGED = {"conflict", "no_conflict"}
FAILED = {"timeout", "llm_error", "missing_evidence", "parse_error"}
RUN_STATES = {"completed", "partial", "failed", "no_candidates"}
RULE_VERSION = "rf05-v4"
_LOCKS = {}
_LOCK_GUARD = threading.Lock()


class ConsistencyConflict(Exception):
    """Stable refusal code. Never include provider or filesystem text."""


@dataclass(frozen=True)
class AuditContext:
    base: Path
    publish_guard: Callable = nullcontext
    cancel_event: threading.Event | None = None
    client_error: str = "llm_configuration"


_CONTEXT = ContextVar("consistency_context", default=None)


@contextmanager
def audit_context(**kwargs):
    """Bind request-scoped hooks while preserving the two-argument runner API."""
    token = _CONTEXT.set(AuditContext(**kwargs))
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def _context():
    return _CONTEXT.get() or AuditContext(BASE_DIR)


def report_lock(path):
    with _LOCK_GUARD:
        return _LOCKS.setdefault(Path(path).resolve(), threading.Lock())


def _check_cancel(event):
    if event is not None and event.is_set():
        raise CancelledError()


def _hash(data):
    return sha256(data).hexdigest()


def _digest(value):
    return _hash(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                            sort_keys=True, default=str).encode())


def _pair_key(a, b):
    return json.dumps(sorted((a, b)), ensure_ascii=False, separators=(",", ":"))


def _doc_evidence(doc: dict, raw_dir: Path, *, snapshot=None) -> dict:
    """Hash the complete source independently of the excerpt actually disclosed."""
    summary = doc.get("abstract_short") or doc.get("abstract") or ""
    try:
        raw = (snapshot.texts[doc["id"]] if snapshot else
               (raw_dir / f"{doc['id']}.txt").read_bytes().decode("utf-8"))
    except FileNotFoundError:
        raw = None
    if not (summary.strip() or (raw or "").strip()):
        raise ValueError("missing_evidence")
    excerpt = "\n\n".join(filter(None, [
        f"[摘要] {summary}" if summary else "",
        f"[原文片段]\n{raw}" if raw else "",
    ]))[:2000]
    return dict(title=doc.get("title") or doc["id"], excerpt=excerpt,
                full_text_sha256=_digest([summary, raw]),
                evidence_excerpt_sha256=_hash(excerpt.encode()))


def _evidence_map(index, raw_dir):
    evidence = {}
    for doc in index["documents"]:
        try:
            evidence[doc["id"]] = _doc_evidence(doc, raw_dir)
        except (OSError, ValueError):
            evidence[doc["id"]] = None
    return evidence


def _pair(a, b, evidence):
    pair = dict(doc_a=a, doc_b=b, pair_key=_pair_key(a, b), outcome="pending", retryable=True,
                pair_evidence_hash=None)
    if evidence.get(a) and evidence.get(b):
        for field in ("full_text_sha256", "evidence_excerpt_sha256"):
            pair[field] = {d: evidence[d][field] for d in (a, b)}
        if "library_id" in evidence[a]:
            pair["pair_evidence_hash"] = _digest({d: {k:evidence[d][k] for k in (
                "library_id", "doc_version_id", "compile_id", "title", "full_text_sha256")}
                for d in (a, b)})
        else:
            pair["pair_evidence_hash"] = _digest(pair["full_text_sha256"])
    return pair


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value)


def _verdict(row):
    if not isinstance(row, dict) or type(row.get("has_conflict")) is not bool:
        return None
    if not _number(row.get("confidence")):
        return None
    result = dict(has_conflict=row["has_conflict"], confidence=row["confidence"])
    for key in ("conflict_point", "reasoning_chain"):
        text = row.get(key, "")
        if not isinstance(text, str) or (row["has_conflict"] and not text.strip()):
            return None
        result[key] = text.strip()
    return result


def _parse_batch(content, expected):
    try:
        payload = json.loads(content)
    except (ValueError, TypeError, RecursionError):
        return {}
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    answers = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        a, b = row.get("doc_a"), row.get("doc_b")
        if not isinstance(a, str) or not isinstance(b, str):
            continue
        key = _pair_key(a, b)
        if key not in expected:
            continue
        result = _verdict(row)
        if key in answers and answers[key] != result:
            result = None
        answers[key] = result
    return answers


def _provider_error(exc):
    if is_quota_error(exc):
        return "model_quota", False
    if (getattr(exc, "status_code", None) in (401, 403)
            or type(exc).__name__ in ("AuthenticationError", "PermissionDeniedError")):
        return "authentication", False
    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return "timeout", True
    return "llm_error", True


def _describe(pair, evidence, i):
    a, b = pair["doc_a"], pair["doc_b"]
    return (f"[对{i}] doc_a={a} doc_b={b}\n"
            f"文档A《{evidence[a]['title']}》:\n{evidence[a]['excerpt']}\n\n"
            f"文档B《{evidence[b]['title']}》:\n{evidence[b]['excerpt']}")


def detect_contradictions_batch_detailed(
    pairs, client, model, *, index=None, raw_dir=None, batch_size=5, timeout=60,
    evidence=None, cancel_event=None, metrics=None,
) -> list[dict]:
    """每项独立验证。致命服务错误后保留未提交的 pending 项。"""
    if not pairs:
        return []
    if evidence is None:
        evidence = _evidence_map(index if index is not None else _load_index(), raw_dir or RAW_DIR)
    rows = [_pair(a, b, evidence) for a, b in pairs]
    for start in range(0, len(rows), batch_size):
        _check_cancel(cancel_event)
        batch = []
        for row in rows[start:start + batch_size]:
            if not row["pair_evidence_hash"]:
                row.update(outcome="missing_evidence", error="missing_evidence", retryable=False)
            else:
                batch.append(row)
        if not batch:
            continue
        if client is None:
            for row in batch:
                row.update(outcome="llm_error", error=_context().client_error, retryable=True)
            break
        prompt = "\n\n".join(_describe(p, evidence, i) for i, p in enumerate(batch, 1))
        if metrics is not None:
            metrics["batch_count"] += 1
        try:
            resp = client.chat.completions.create(
                model=model, timeout=timeout, temperature=0.0,
                messages=[{"role": "system", "content": BATCH_CONTRADICTION_SYSTEM},
                          {"role": "user", "content": prompt}],
                response_format={"type": "json_object"}, extra_body={"enable_thinking": False},
            )
        except Exception as exc:
            error, continue_batches = _provider_error(exc)
            for row in batch:
                row.update(outcome="timeout" if error == "timeout" else "llm_error",
                           retryable=True, error=error)
            if not continue_batches:
                break
            continue
        try:
            answers = _parse_batch(resp.choices[0].message.content, {p["pair_key"] for p in batch})
        except (AttributeError, IndexError, TypeError, KeyError):
            answers = {}
        for row in batch:
            result = answers.get(row["pair_key"])
            if result is None:
                row.update(outcome="parse_error", error="parse_error")
            else:
                row.update(result, outcome="conflict" if result["has_conflict"] else "no_conflict",
                           retryable=False)
    return rows


def detect_contradictions_batch(pairs, client, model, *, index=None, raw_dir=None,
                                batch_size=5, timeout=60) -> list[dict | None]:
    rows = detect_contradictions_batch_detailed(
        pairs, client, model, index=index, raw_dir=raw_dir, batch_size=batch_size, timeout=timeout)
    return [_verdict(row) if row["outcome"] in JUDGED else None for row in rows]


def _parse_contradiction_json(content):
    try:
        return _verdict(json.loads(content))
    except (TypeError, ValueError):
        return None


def _load_index():
    return yaml.safe_load(INDEX_FILE.read_bytes())


@dataclass
class Inputs:
    candidates: list
    evidence: dict
    fingerprint: str
    error: str | None = None


def _valid_string(value):
    return isinstance(value, str) and bool(value.strip())


def _graph(data, *, entity=False):
    edges = data["edges"]
    if not isinstance(edges, list):
        raise ValueError
    keys = ("source", "target", "doc_id") if entity else ("source", "target")
    for edge in edges:
        if not all(_valid_string(edge[k]) for k in keys):
            raise ValueError
        if not _number(edge.get("confidence", 1)) or not isinstance(edge.get("type", ""), str):
            raise ValueError
    return edges


def _optional_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _inputs(base, model, *, index=None, kg_file=None, entity_file=None, raw_dir=None):
    """Freeze inputs once. Even invalid inputs get an identity for the publish check."""
    configured = os.getenv("RELATE_MODEL") or os.getenv("SEARCH_MODEL") or "gpt-4o"
    identity = dict(model=model, configured_model=configured, version=RULE_VERSION, threshold=MIN_CONFIDENCE,
                    types=sorted(STRONG_RELATION_TYPES), prompt=BATCH_CONTRADICTION_SYSTEM)
    from api.publish_reader import snapshot_for
    snap = snapshot_for(base)
    if snap:
        evidence = {}
        for doc in snap.index["documents"]:
            key = doc["id"]
            try:
                value = _doc_evidence(doc, None, snapshot=snap)
            except ValueError as exc:
                if str(exc) != "missing_evidence":
                    raise
                value = None
            if value is None:
                evidence[key] = None
                continue
            value.update(library_id=snap.row["library_id"], doc_version_id=doc["doc_version_id"],
                         compile_id=doc["compile_id"])
            evidence[key] = value
        pairs = [p for p in find_contradiction_candidates(snap.kg["edges"], snap.entity["edges"])
                 if set(p) <= evidence.keys()]
        identity.update(generation=snap.cache_scope, candidates=pairs)
        error = "missing_evidence" if None in evidence.values() else None
        return Inputs(pairs, evidence, _digest(identity), error)
    try:
        files = [base / "wiki/index.yaml", kg_file or base / "meta/relations/knowledge_graph.yaml",
                 entity_file or base / "meta/ontology/entity_relations.yaml"]
        blobs = [_optional_bytes(p) if i or index is None else yaml.safe_dump(index).encode()
                 for i, p in enumerate(files)]
        identity["files"] = [_hash(blob) if blob is not None else None for blob in blobs]
        idx = yaml.safe_load(blobs[0]) if blobs[0] is not None else {}
        docs = idx["documents"]
        if not isinstance(docs, list):
            raise ValueError
        ids = set()
        for doc in docs:
            name = doc["id"]
            if (not _valid_string(name) or name in ids or any(c in name for c in "/\\:\0")
                    or not isinstance(doc.get("abstract_short") or doc.get("abstract") or "", str)):
                raise ValueError
            ids.add(name)
        kg, ent = [_graph(yaml.safe_load(blob), entity=i == 1) if blob is not None else []
                   for i, blob in enumerate(blobs[1:])]
        pairs = [p for p in find_contradiction_candidates(kg, ent) if set(p) <= ids]
        evidence = _evidence_map(idx, raw_dir or base / "raw")
        identity.update(candidates=pairs, documents={
            k: v["full_text_sha256"] if v else None for k, v in evidence.items()})
        error = "missing_evidence" if None in evidence.values() else None
        return Inputs(pairs, evidence, _digest(identity), error)
    except (OSError, KeyError, ValueError, TypeError, yaml.YAMLError, RecursionError):
        return Inputs([], {}, _digest(identity), "invalid_input")


def _live_inputs(base, report):
    return _inputs(base, report["model"])


def _current(report, live):
    report["input_current"] = None if live.error else live.fingerprint == report["index_fingerprint"]
    report["input_check_error"] = live.error


def _project(report, live=None):
    eligible = set(live.candidates) if live else None
    hits = []
    for key, row in report.get("effective_pair_verdicts", {}).items():
        if row["outcome"] != "conflict" or (live is None and row.get("source") == "suspended"):
            continue
        a, b = row["doc_a"], row["doc_b"]
        if live is not None:
            if (a, b) not in eligible or key != _pair_key(a, b):
                continue
            digest = _pair(a, b, live.evidence)["pair_evidence_hash"]
            if not digest or digest != row.get("pair_evidence_hash"):
                continue
        hits.append(row)
    return hits


def extract_effective_contradictions(report, *, base_dir=None, verify_live=True):
    if (not report or report.get("publish_confirmed") is not True
            or report.get("run_status") not in RUN_STATES
            or type(report.get("schema_version")) is not int or report["schema_version"] < 2):
        return []
    live = _live_inputs(Path(base_dir or _context().base), report) if verify_live else None
    return _project(report, live)


def project_active_report(report, base):
    """Return a live projection without modifying the archived run or its reference."""
    if not report.get("model") or not report.get("publish_confirmed"):
        return dict(report, pair_results=[], effective_pair_verdicts={}, contradictions=[],
                    effective_contradictions=[], total=0, conflict_count=0, conflicts_count=0,
                    candidates_total=0, candidates_checked=0, judged_count=0, failed_count=0,
                    pending_count=0, failed_pairs=[], no_conflict_count=0)
    live = _live_inputs(base, report)
    eligible = {_pair_key(a,b): _pair(a,b,live.evidence)["pair_evidence_hash"] for a,b in live.candidates}

    def current(row):
        key = _pair_key(row["doc_a"], row["doc_b"])
        return (key in eligible and bool(eligible[key]) and key == row["pair_key"]
                and eligible[key] == row["pair_evidence_hash"])

    rows = [r for r in report["pair_results"] if current(r)]
    verdicts = {k:r for k,r in report["effective_pair_verdicts"].items() if current(r)}
    result = dict(report, pair_results=rows, effective_pair_verdicts=verdicts)
    result.update(_summary(rows, live.error))
    result["effective_contradictions"] = _project(result, live)
    return result


def _status(n, judged, error):
    if not n:
        return "failed" if error == "invalid_input" else "no_candidates"
    if not judged:
        return "failed"
    return "completed" if n == judged else "partial"


def _summary(rows, error):
    judged = sum(r["outcome"] in JUDGED for r in rows)
    failed = [r for r in rows if r["outcome"] in FAILED]
    pending = sum(r["outcome"] == "pending" for r in rows)
    conflicts = [r for r in rows if r["outcome"] == "conflict"]
    if len(rows) != judged + len(failed) + pending:
        raise ValueError
    return dict(run_status=_status(len(rows), judged, error), candidates_total=len(rows),
                candidates_checked=judged, judged_count=judged, failed_count=len(failed),
                pending_count=pending, failed_pairs=failed, contradictions=conflicts,
                total=len(conflicts), conflicts_count=len(conflicts), conflict_count=len(conflicts),
                no_conflict_count=judged - len(conflicts))


def _merge(rows, previous, run_id, timestamp):
    """Only the latest confirmed verdict can survive a failure, including a negative."""
    old = previous.get("effective_pair_verdicts", {})
    seq = previous.get("verdict_seq", 0)
    effective = {}
    for row in rows:
        key = row["pair_key"]
        if row["outcome"] in JUDGED:
            if "verified_run_id" not in row:
                seq += 1
                row.update(verified_run_id=run_id, verdict_seq=seq, detected_at=timestamp)
            effective[key] = dict(row, source="current")
        elif key in old and row["pair_evidence_hash"] is None:
            # Only a matching live digest may reactivate this last signed verdict.
            effective[key] = dict(old[key], source="suspended")
        elif (key in old and row["pair_evidence_hash"]
              and row["pair_evidence_hash"] == old[key]["pair_evidence_hash"]):
            effective[key] = dict(old[key], source="carried_forward")
    return effective, seq


def _empty(status):
    return dict(run_status=status, total=0, contradictions=[], effective_contradictions=[],
                last_updated=None, persisted=False, publish_confirmed=False, input_current=None)


def _validate(report):
    if (not isinstance(report, dict) or not isinstance(report.get("contradictions"), list)
            or type(report.get("total")) is not int
            or report["total"] != len(report["contradictions"])):
        raise ValueError
    if any(k in report and report[k] != report["total"] for k in ("conflict_count", "conflicts_count")):
        raise ValueError
    if "schema_version" not in report and "run_id" not in report:
        return False
    if (report["schema_version"] < 2 or not _valid_string(report["run_id"])
            or not _valid_string(report["index_fingerprint"]) or not _valid_string(report["model"])):
        raise ValueError
    rows = report["pair_results"]
    if not isinstance(rows, list) or len({row["pair_key"] for row in rows}) != len(rows):
        raise ValueError
    for k, value in _summary(rows, report.get("input_error")).items():
        if type(report[k]) is not type(value) or report[k] != value:
            raise ValueError
    effective = report["effective_pair_verdicts"]
    for key, row in effective.items():
        if (row["outcome"] not in JUDGED or key != _pair_key(row["doc_a"], row["doc_b"])
                or not _verdict(row) or not row["pair_evidence_hash"]):
            raise ValueError
    return True


_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError, RecursionError)


@dataclass(frozen=True)
class Store:
    base: Path
    path: Path

    @property
    def directory(self):
        return self.base / ".runtime/consistency-snapshots"

    @property
    def state(self):
        return self.directory / "published_state.yaml"

    def archive(self, rid):
        if not isinstance(rid, str) or len(rid) != 32 or not all(c in "0123456789abcdef" for c in rid):
            raise ValueError
        return self.directory / "runs" / (rid + ".yaml")

    @property
    def decision(self):
        return self.directory / "publication.json"

    def identity(self):
        return tuple(_hash(blob) if blob is not None else None
                     for blob in map(_optional_bytes, (self.path, self.state, self.decision)))

    @staticmethod
    def _record(state, pending=None):
        record = dict(confirmed=state, pending=pending)
        return json.dumps(dict(record=record, checksum=_digest(record)), sort_keys=True).encode()

    def _selected(self, main_hash=None):
        """A prepared publication still selects the previous verified state, even after a crash."""
        decision = _optional_bytes(self.decision)
        raw = _optional_bytes(self.state)
        if decision is None:
            # Pre-journal snapshots have no independent final confirmation.
            if raw is not None:
                raise ValueError
            return {}, False
        envelope = json.loads(decision)
        record = envelope["record"]
        if _digest(record) != envelope["checksum"]:
            raise ValueError
        state, pending = record["confirmed"], record["pending"]
        if pending is not None:
            # Accept only the exact old/new files in this window. Never infer
            # authority from a different run_id or scan the archive directory.
            if (_hash(raw) if raw is not None else None) not in pending["states"]:
                raise ValueError
            if main_hash is not None and main_hash not in pending["mains"]:
                raise ValueError
            return state, True
        if raw is None or yaml.safe_load(raw) != state:
            raise ValueError
        if main_hash is not None and main_hash != state["main_report_sha256"]:
            raise ValueError
        return state, False

    def _output(self, path):
        from api.publish_reader import active_snapshot, check_output
        return check_output(active_snapshot().base, path) if active_snapshot() else path

    def _commit(self, state):
        # All fallible candidate validation precedes this single visibility change.
        ready = self.directory / "publication.ready"
        durable_write_bytes(self._output(ready), self._record(state))
        os.replace(self._output(ready), self._output(self.decision))

    def snapshot(self, rid, digest):
        data = self.archive(rid).read_bytes()
        if _hash(data) != digest:
            raise ValueError
        report = yaml.safe_load(data)
        if not _validate(report) or report["run_id"] != rid:
            raise ValueError
        return report

    def history(self, state, live):
        rid = state.get("last_complete_run_id")
        if not rid:
            return None
        try:
            complete = self.snapshot(rid, state["last_complete_run_sha256"])
            if complete["run_status"] != "completed":
                raise ValueError
            _current(complete, live)
            return dict(complete, available=True, persisted=True, publish_confirmed=True)
        except _READ_ERRORS:
            return dict(available=False, reason="snapshot_unavailable_or_corrupt", run_id=rid)

    def _confirmed(self, state, live, *, pending=False):
        rid = state["confirmed_run_id"]
        digest = state["confirmed_run_sha256"]
        confirmed = self.snapshot(rid, digest)
        live = live or _live_inputs(self.base, confirmed)
        _current(confirmed, live)
        confirmed.update(publish_confirmed=True, persisted=True, run_sha256=digest,
                         disk_state="replaced_unverified" if pending else "confirmed",
                         last_complete_report=self.history(state, live),
                         effective_contradictions=_project(confirmed, live))
        return confirmed

    def read(self, live=None):
        raw = _optional_bytes(self.path)
        state, pending = self._selected(_hash(raw) if raw is not None else None)
        if pending:
            if not state:
                return dict(_empty("not_run"), disk_state="replaced_unverified"), {}
            return self._confirmed(state, live, pending=True), state
        if raw is None and not state:
            return _empty("not_run"), {}
        main = yaml.safe_load(raw)
        if not _validate(main) and not state:
            return {**main, "run_status": "legacy_unverified", "publish_confirmed": False,
                    "persisted": False, "input_current": None, "effective_contradictions": []}, {}
        if (not state or main["run_id"] != state["confirmed_run_id"]
                or main["run_sha256"] != state["confirmed_run_sha256"]):
            raise ValueError
        return self._confirmed(state, live), state

    def load(self, live=None):
        try:
            return self.read(live)
        except _READ_ERRORS:
            return _empty("corrupt_report"), {}

    def previous_for_merge(self):
        """A damaged main file cannot erase independent, verified state references."""
        try:
            state, _ = self._selected()
            prior = self.snapshot(state["confirmed_run_id"], state["confirmed_run_sha256"])
            return prior, state
        except _READ_ERRORS:
            return {}, {}

    def _disk_state(self, before, rid):
        try:
            if self.identity()[:2] == before[:2]:
                return "unchanged"
            main = yaml.safe_load(self.path.read_bytes())
            if main["run_id"] != rid or not _validate(main):
                return "unreadable"
            snapshot = self.snapshot(rid, main["run_sha256"])
            if any(main[k] != v for k, v in snapshot.items()):
                return "unreadable"
            if self.state.exists():
                self.read()
            return "replaced_unverified"
        except _READ_ERRORS:
            return "unreadable"

    def publish(self, report, state, before, live):
        rid = report["run_id"]
        history = {k: state.get(k) for k in ("last_complete_run_id", "last_complete_run_sha256")}
        try:
            archive = self.archive(rid)
            durable_write_yaml(self._output(archive), report, no_overwrite=True)
            digest = _hash(archive.read_bytes())
            if self.snapshot(rid, digest) != report:
                raise ValueError
            if report["run_status"] == "completed":
                history.update(last_complete_run_id=rid, last_complete_run_sha256=digest)
            ref = (dict(run_id=history["last_complete_run_id"],
                        run_sha256=history["last_complete_run_sha256"])
                   if history["last_complete_run_id"] else None)
            main = dict(report, run_sha256=digest, last_complete_report=ref)
            # Prepare a recovery checkpoint *before* either mutable file changes.
            # A second interrupted run carries forward the same confirmed base.
            main_hash = _hash(yaml.dump(main, allow_unicode=True, sort_keys=False).encode())
            new_state = dict(history, confirmed_run_id=rid, confirmed_run_sha256=digest,
                             main_report_sha256=main_hash)
            state_hash = _hash(yaml.dump(new_state, allow_unicode=True, sort_keys=False).encode())
            pending = dict(mains=[before[0], main_hash], states=[before[1], state_hash])
            original = _optional_bytes(self.state)
            durable_write_bytes(self._output(self.decision), self._record(state, pending))
            durable_write_yaml(self._output(self.path), main)
            if _hash(self.path.read_bytes()) != main_hash:
                raise ValueError
            confirmed = None
            try:
                durable_write_yaml(self._output(self.state), new_state)
                if _hash(self.state.read_bytes()) != state_hash or _hash(self.path.read_bytes()) != main_hash:
                    raise ValueError
                confirmed = self._confirmed(new_state, live)
                self._commit(new_state)
            except Exception:
                if confirmed is not None and self.decision.read_bytes() == self._record(new_state):
                    # The verified decision already crossed the atomic commit point.
                    confirmed["durability_warning"] = "post_commit_error"
                else:
                    # Compatibility mirror only. Recovery does not depend on this write.
                    if original is not None and _optional_bytes(self.state) != original:
                        durable_write_bytes(self._output(self.state), original)
                    raise
            try:
                fsync_parent_directory(self.decision)
            except OSError:
                # The atomic switch has already committed. Report durability separately.
                confirmed["durability_warning"] = "directory_sync_failed"
            return confirmed
        except Exception:
            _current(report, live)
            return dict(report, persisted=False, publish_confirmed=False,
                        disk_state=self._disk_state(before, rid), persistence_error="publication_failed",
                        effective_contradictions=[], last_complete_report=self.history(state, live))


def _store(path=None):
    base = _context().base
    if path is not None:
        path = Path(path)
        if path.parent.name == "consistency" and path.parent.parent.name == "meta":
            base = path.resolve().parents[2]
    return Store(base, path or base / "meta/consistency/contradictions.yaml")


def load_contradictions(path: Path | None = None) -> dict:
    return _store(path).load()[0]


def _retry_pairs(previous, base_run_id, frozen):
    status = previous["run_status"]
    if status == "legacy_unverified":
        raise ConsistencyConflict("legacy_report_not_retryable")
    if status == "corrupt_report":
        raise ConsistencyConflict("corrupt_report")
    if not base_run_id or base_run_id != previous.get("run_id"):
        raise ConsistencyConflict("stale_run")
    if previous["index_fingerprint"] != frozen.fingerprint:
        raise ConsistencyConflict("input_changed")
    retry = [(p["doc_a"], p["doc_b"]) for p in previous["pair_results"]
             if p["outcome"] in {"pending", "llm_error", "timeout", "parse_error"}]
    if not retry:
        raise ConsistencyConflict("no_retryable_pairs")
    return retry


@contextmanager
def _input_guard(ctx, base):
    from api.publish_reader import bind_snapshot, snapshot_for
    if ctx.publish_guard is not nullcontext:
        with ctx.publish_guard():
            yield
        return
    from api.publish_transactions import PUBLISH_STATE_LOCK
    with PUBLISH_STATE_LOCK:
        with bind_snapshot(None):
            snap = snapshot_for(base)
        if snap:
            with bind_snapshot(snap):
                yield
            return
    yield


def run_consistency_check(client, model: str, *, kg_file=None, entity_file=None, out_file=None,
                          index=None, raw_dir=None, batch_size=5, timeout=60,
                          retry_failed_only=False, base_run_id=None, cancel_event=None) -> dict:
    """The worker owns the path lock, including the entire publication window."""
    store = _store(out_file)
    ctx = _context()
    event = cancel_event or ctx.cancel_event
    lock = report_lock(store.path)
    if not lock.acquire(blocking=False):
        raise ConsistencyConflict("consistency_busy")
    try:
        started = time.monotonic()
        _check_cancel(event)
        options = dict(index=index, raw_dir=raw_dir, kg_file=kg_file, entity_file=entity_file)
        from api.publish_reader import active_snapshot
        with _input_guard(ctx, store.base):
            before = store.identity()
            frozen = _inputs(store.base, model, **options) if active_snapshot() else None
        if frozen is None:
            frozen = _inputs(store.base, model, **options)
        if retry_failed_only:
            previous, state = store.load(frozen)
            pairs = _retry_pairs(previous, base_run_id, frozen)
        else:
            previous, state = store.previous_for_merge()
            pairs = frozen.candidates
        if pairs and client is None:
            # Nothing can be submitted. Preserve the last confirmed run and its retry base.
            return dict(_empty("failed"), status="error", error_code=ctx.client_error,
                        candidates_checked=0, last_complete_report=store.history(state, frozen))
        metrics = {"batch_count": 0}
        rows = detect_contradictions_batch_detailed(
            pairs, client, model, evidence=frozen.evidence, batch_size=batch_size,
            timeout=timeout, cancel_event=event, metrics=metrics)
        if retry_failed_only:
            updated = {row["pair_key"]: row for row in rows}
            rows = [updated.get(old["pair_key"], old) for old in previous["pair_results"]]
        timestamp = datetime.now(TZ_CST).isoformat()
        rid = uuid4().hex
        effective, seq = _merge(rows, previous, rid, timestamp)
        report = dict(schema_version=2, run_id=rid, model=model, rule_version=RULE_VERSION,
                      index_fingerprint=frozen.fingerprint, input_error=frozen.error,
                      last_updated=timestamp, pair_results=rows, verdict_seq=seq,
                      effective_pair_verdicts=effective, **_summary(rows, frozen.error), **metrics,
                      duration_ms=round((time.monotonic() - started) * 1000))
        report["effective_contradictions"] = _project(report, frozen)
        _check_cancel(event)
        with _input_guard(ctx, store.base):
            live = _inputs(store.base, model, **options)
            if live.fingerprint != frozen.fingerprint:
                raise ConsistencyConflict("input_changed")
            if store.identity() != before:
                raise ConsistencyConflict("stale_run")
            _check_cancel(event)
            return store.publish(report, state, before, live)
    finally:
        lock.release()


def contradictions_for_docs(
    doc_ids: list[str],
    contradictions: list[dict] | None = None,
) -> list[dict]:
    """筛选涉及给定文档集合的已知矛盾(供 Layer3 在 Top 文档间查)。

    纯函数:便于单测。contradictions 为 None 时读文件。
    """
    if contradictions is None:
        contradictions = extract_effective_contradictions(load_contradictions())
    target = set(doc_ids)
    hits = []
    for c in contradictions:
        if c.get("doc_a") in target and c.get("doc_b") in target:
            hits.append(c)
    return hits
