"""知识库健康审查。检测结果与报告、日志写入状态分别记录。"""
import os
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import yaml

from api import durable_fs
from scripts import logger
from scripts.search import llm_call_json, get_llm_client

_DEFAULT_LOGGER = logger.global_logger
_WRITE_LOCKS = {}
_LOCK_GUARD = threading.Lock()


def _read(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _valid_id(value):
    return isinstance(value, str) and bool(value.strip())


def _documents(wiki):
    docs = _read(wiki / "index.yaml")["documents"]
    if not isinstance(docs, list) or not all(_valid_id(d["id"]) for d in docs):
        raise ValueError
    if len({d["id"] for d in docs}) != len(docs):
        raise ValueError
    return docs


def _edges(data, key, target, source=None):
    items = data[key]
    if not isinstance(items, list):
        raise ValueError
    result = []
    for edge in items:
        a, b = source if source is not None else edge["source"], edge[target]
        if not _valid_id(a) or not _valid_id(b):
            raise ValueError
        result.append((a, b))
    return result


def _relations(directory):
    try:
        return "knowledge_graph", _edges(_read(directory / "knowledge_graph.yaml"), "edges", "target")
    except FileNotFoundError:
        pass
    except Exception:
        return "kg_corrupt", None

    edges = []
    try:
        paths = [p for p in directory.iterdir() if p.match("*.relations.yaml")]
    except FileNotFoundError:
        paths = []
    except OSError:
        return "per_doc_corrupt", None
    if not paths:
        return "relations_unavailable", None
    for path in paths:
        try:
            doc = _read(path)
            if not _valid_id(doc["doc_id"]):
                raise ValueError
            edges.extend(_edges(doc, "relations", "target_doc_id", doc["doc_id"]))
        except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, RecursionError):
            return "per_doc_corrupt", None
    return "per_doc_fallback", edges


def _valid_item(item, ids):
    if not isinstance(item, dict) or not _valid_id(item.get("conflict")):
        return False
    docs = item.get("docs")
    return (isinstance(docs, list) and len(docs) >= 2
            and all(_valid_id(d) and d in ids for d in docs) and len(set(docs)) >= 2)


from api.publish_reader import active_snapshot, check_output, snapshot_for, bind_snapshot


class Linter:
    def __init__(self, base_dir="."):
        self.base_dir = Path(base_dir)
        self.wiki_dir = self.base_dir / "wiki"
        self.meta_dir = self.base_dir / "meta"
        self.orphans_status = self.contradictions_status = None
        self.checked_docs_count = self.total_docs_count = 0

    def detect_orphan_pages(self) -> list[str]:
        self.orphans_status, self.relations_source, self.orphans_error = "failed", None, None
        try:
            snap = snapshot_for(self.base_dir)
            ids = {doc["id"] for doc in (snap.index["documents"] if snap else _documents(self.wiki_dir))}
        except FileNotFoundError:
            self.orphans_error = "index_missing"
            return []
        except Exception:
            self.orphans_error = "index_corrupt"
            return []
        linked = set()
        if snap:
            source, edges = "knowledge_graph", [(e["source"], e["target"]) for e in snap.kg["edges"]]
        else:
            source, edges = _relations(self.meta_dir / "relations")
        if edges is None:
            if ids or source != "relations_unavailable":
                self.orphans_error = source
                return []
        else:
            self.relations_source = source
            for a, b in edges:
                if a != b and a in ids and b in ids:
                    linked.update((a, b))
        self.orphans_status = "completed"
        return sorted(ids - linked)

    def detect_missing_concepts(self) -> list[str]:
        return []  # 尚未实现，调用方须标记 not_evaluated

    def detect_contradictions(self, client=None, model=None, *, client_factory=None) -> list[dict]:
        self.contradictions_status, self.contradictions_error = "failed", None
        self.checked_docs_count = self.total_docs_count = 0
        try:
            snap = snapshot_for(self.base_dir)
            docs = snap.index["documents"] if snap else _documents(self.wiki_dir)
        except Exception:
            self.contradictions_error = "index_unavailable"
            return []
        self.total_docs_count = len(docs)
        if len(docs) < 2:
            self.contradictions_status = "skipped_insufficient_docs"
            return []
        sample = docs[:10]
        context = "\n---\n".join(
            f"doc_id: {d['id']}\n摘要: {d.get('abstract_short', '')}" for d in sample
        )
        system = """请核查文档摘要中的矛盾与陈旧信息，仅输出 JSON。
{"contradictions": [{"docs": ["doc_A", "doc_B"], "conflict": "具体矛盾描述"}]}
没有矛盾时输出 {"contradictions": []}。"""
        try:
            if client is None:
                client = (client_factory or get_llm_client)()
            self.checked_docs_count = len(sample)
            result = llm_call_json(client, model or os.getenv("SEARCH_MODEL", "gpt-4o"), system, context)
        except Exception:
            self.contradictions_error = "model_unavailable"
            return []
        items = result.get("contradictions") if isinstance(result, dict) else None
        ids = {d["id"] for d in sample}
        if not isinstance(items, list) or not all(_valid_item(item, ids) for item in items):
            self.contradictions_error = "invalid_response"
            return []
        self.contradictions_status = "completed"
        return items

    def run_lint(self, orphans=None, missing=None, contradictions=None, *,
                 missing_concepts_status=None, client_factory=None):
        """复用已给定结果。未提供的检测项只执行一次。"""
        if not active_snapshot():
            snap = snapshot_for(self.base_dir)
            if snap:
                with bind_snapshot(snap):
                    return self.run_lint(orphans, missing, contradictions,
                                         missing_concepts_status=missing_concepts_status,
                                         client_factory=client_factory)
        print("🔍 知识库健康审查开始")
        if orphans is None:
            orphans = self.detect_orphan_pages()
        if missing is None:
            missing = self.detect_missing_concepts()
            missing_concepts_status = "not_evaluated"
        if contradictions is None:
            contradictions = self.detect_contradictions(client_factory=client_factory)

        now = datetime.now()
        run_id = uuid4().hex
        statuses = {
            "orphans": vars(self).get("orphans_status") or "completed",
            "missing_concepts": missing_concepts_status or "completed",
            "contradictions": vars(self).get("contradictions_status") or "completed",
        }
        completed = list(statuses.values()).count("completed")
        overall = "completed" if completed == 3 else "partial" if completed else "failed"
        report = dict(run_id=run_id, generated_at=now.isoformat(), overall_status=overall,
                      persisted=False, persistence_error=None, log_recorded=False, log_error=None,
                      relations_source=vars(self).get("relations_source"),
                      orphans_error=vars(self).get("orphans_error"),
                      contradictions_error=vars(self).get("contradictions_error"),
                      contradictions_checked_docs=vars(self).get("checked_docs_count", 0),
                      contradictions_total_docs=vars(self).get("total_docs_count", 0))
        lines = ["# 知识库健康审查报告", f"日期: {now:%Y-%m-%d %H:%M:%S}",
                 f"run_id: {run_id}", f"检测状态: {overall}",
                 f"关系来源: {report['relations_source'] or '—'}",
                 f"矛盾检查抽样范围: {report['contradictions_checked_docs']}/{report['contradictions_total_docs']}"]
        labels = {"not_evaluated": "未评估", "skipped_insufficient_docs": "文档不足，已跳过",
                  "failed": "检测失败"}
        for key, title, unit, items in [
            ("orphans", "孤立页面检测", "个", orphans),
            ("missing_concepts", "概念缺失检测", "个", missing),
            ("contradictions", "矛盾与陈旧检查", "处", contradictions),
        ]:
            status = statuses[key]
            report[key + "_status"] = status
            report[key + "_count"] = len(items) if status == "completed" else None
            label = labels.get(status, f"{len(items)} {unit}")
            lines.extend(["", f"## {title} ({label})", status])
            if status == "failed":
                prefix = "LLM 调用失败" if report.get(key + "_error") == "model_unavailable" else "原因"
                lines.append(f"{prefix}: {report.get(key + '_error')}")
            elif status == "completed":
                for item in items:
                    if key == "contradictions":
                        lines.append(f"- 【冲突文档: {', '.join(item['docs'])}】 {item['conflict']}")
                    else:
                        lines.append(f"- {item}")

        path = self.wiki_dir / f"lint_report_{now:%Y%m%d}.md"
        with _LOCK_GUARD:
            lock = _WRITE_LOCKS.setdefault(path.resolve(), threading.Lock())
        with lock:
            try:
                if active_snapshot():
                    check_output(self.base_dir, path)
                durable_fs.durable_write_bytes(path, "\n".join(lines).encode("utf-8"))
                report["persisted"] = True
            except Exception:
                report["persistence_error"] = "report_write_failed"
            try:
                sink = logger.global_logger
                if sink is _DEFAULT_LOGGER:
                    sink = logger.ActivityLogger(self.wiki_dir)
                if active_snapshot():
                    check_output(self.base_dir, sink.log_file)
                sink.log(action="lint", target="wiki/index.yaml",
                         details=f"{run_id} {overall} {path.name} persisted={report['persisted']}")
                report["log_recorded"] = True
            except Exception:
                report["log_error"] = "log_write_failed"
        return report


if __name__ == "__main__":
    Linter().run_lint()
