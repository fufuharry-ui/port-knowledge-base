"""Eager immutable-generation reads. A request owns exactly one in-memory view."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from api import publish_store as store
from api import publish_transactions as tx
from api.publish_binding import PublishError, read, require, present, entries
from api.runtime_guard import redirected, realpath_norm, load_compile_runtime_config

_active = ContextVar("published_snapshot", default=None)


def active_snapshot():
    return _active.get()


@contextmanager
def bind_snapshot(snapshot):
    key = _active.set(snapshot)
    try:
        yield
    finally:
        _active.reset(key)


async def bound_stream(iterator, snapshot):
    with bind_snapshot(snapshot):
        try:
            async for event in iterator:
                yield event
        finally:
            await iterator.aclose()


def _normalize_public_timestamp(value):
    return value if isinstance(value, str) and value.strip() else None


def _public_job(row):
    result = {key: row[key] for key in ("job_id", "kind", "doc_id", "state",
                                        "base_generation_id", "generation_id")}
    return dict(result, target_doc_version_id=row["reserved_doc_version_id"],
                target_compile_id=row["reserved_compile_id"],
                error_code=row["error_code"] if row["error_code"] in store.PUBLIC_CODES else None)


def _job_order(r):
    return (store.number(r["base_generation_id"], "G"), r["reservation_watermark"]["bytes_len"],
            r["ledger_watermark"]["bytes_len"], int(r["reserved_generation_id"] is None),
            int(not r["allocated_ids"]), store.parsed_job_seq(r["job_id"]), r["job_id"])


def _management(base, history, docs, active):
    rows = {}
    for path in entries(base / store.RECEIPTS / "terminal"):
        if path.suffix == ".yaml":
            r = read(path)
            if set(r) == store.ROW_KEYS_V2_EXT and r["kind"] != "bootstrap":
                rows[r["job_id"]] = r
    current = None
    if active:
        row = tx._row(active)
        if row not in history[:-1]:
            if row["state"] == "COMMITTED" and row != history[-1]:
                row.update(state="RUNNING", generation_id=None)
            current = _public_job(row)
            rows[row["job_id"]] = row
    latest, recent = {}, []
    for r in sorted(rows.values(), key=_job_order, reverse=True):
        doc = r["doc_id"]
        if doc in docs and (r["kind"] != "upload" or doc in r["allocated_ids"]):
            latest.setdefault(doc, _public_job(r))
        elif r["kind"] == "upload" and r["state"] == "ROLLED_BACK" and len(recent) < 10:
            recent.append(_public_job(r))
    return current, latest, recent


@dataclass(frozen=True)
class GenerationHistoryView:
    generation_id: str
    documents: dict
    version_metas: dict


@dataclass(frozen=True)
class PublishedSnapshot:
    base: Path
    row: dict
    generation: dict
    index: dict
    ontology: dict
    kg: dict
    entity: dict
    metadata: dict
    texts: dict
    summaries: dict
    write_busy: bool
    history_rows: tuple[dict, ...]
    history_views: tuple[GenerationHistoryView, ...]
    active_job: dict | None
    latest_jobs_by_doc: dict
    recent_unpublished_jobs: list

    @property
    def busy(self):
        return self.write_busy

    @property
    def cache_scope(self):
        return tuple(self.row[k] for k in ("library_id", "generation_id", "generation_sha256"))

    @property
    def documents(self):
        return self.generation["documents"]

    def catalog(self):
        indexed = store._by_id(self.index["documents"])
        result = []
        for doc, state in self.documents.items():
            if state["status"] == "deleted":
                continue
            item = dict(indexed.get(doc, {}))
            for key in ("title", "file_hash", "source_type", "language", "char_count", "ingested_at"):
                if key in self.metadata[doc]:
                    item.setdefault(key, self.metadata[doc][key])
            for key in ("error_message", "compile_job_id", "error_code"):
                item.pop(key, None)
            meta = self.metadata[doc]
            if "file_hash" in meta:
                item["file_hash"] = meta["file_hash"]
            item["ingested_at"] = _normalize_public_timestamp(item.get("ingested_at"))
            item.update(id=doc, **state, searchable=state["status"] == "compiled",
                        approval_status=meta.get("approval_status") or "unreviewed",
                        latest_job=self.latest_jobs_by_doc.get(doc))
            if not item["searchable"]:
                item.pop("compile_id", None)
            result.append(item)
        return sorted(result, key=lambda d: d["ingested_at"] or "", reverse=True)

    def wiki_index(self):
        docs = self.catalog()
        return dict(total_docs=len(docs), documents=docs, library_mode="v2_active",
                    generation_id=self.row["generation_id"], write_busy=self.write_busy,
                    active_job=self.active_job, recent_unpublished_jobs=self.recent_unpublished_jobs)

    def graph(self):
        nodes = [{"id": d["id"], "title": d.get("title", d["id"])} for d in self.index["documents"]]
        edges = {}
        for edge in self.kg["edges"]:
            kind = edge.get("type", "")
            if not kind.strip():
                kind = "relates_to"
            edges.setdefault((edge["source"], edge["target"], kind), dict(edge, type=kind))
        return dict(nodes=nodes, edges=list(edges.values()), generation_id=self.row["generation_id"])

    def versions(self, doc):
        current = self.documents[doc]
        versions = {}
        for view in self.history_views:
            entry = view.documents.get(doc)
            if not entry or entry["status"] == "deleted":
                continue
            v = entry["doc_version_id"]
            if v not in versions:
                meta = view.version_metas[doc, v]
                versions[v] = dict(
                    doc_version_id=v, first_generation_id=view.generation_id,
                    is_current=v == current["doc_version_id"], title=meta.get("title") or doc,
                    ingested_at=_normalize_public_timestamp(meta.get("ingested_at")),
                    approval_status=meta.get("approval_status") or "unreviewed",
                    char_count=meta.get("char_count") if type(meta.get("char_count")) is int else None,
                    source_type=meta.get("source_type") if isinstance(meta.get("source_type"), str) else None,
                    file_hash=meta.get("file_hash") if isinstance(meta.get("file_hash"), str) else None)
            versions[v].update(compile_id=entry.get("compile_id"), original_present=entry["original_present"])
        return dict(doc_id=doc, generation_id=self.row["generation_id"],
                    current_doc_version_id=current["doc_version_id"], current_compile_id=current.get("compile_id"),
                    latest_job=self.latest_jobs_by_doc.get(doc),
                    versions=[versions[v] for v in sorted(versions, key=lambda v: store.number(v, "V"),
                                                         reverse=True)])


class PublishedSnapshotReader:
    def __init__(self, base, cfg=None):
        self.base = Path(base)
        self.cfg = cfg or load_compile_runtime_config(self.base)

    def load(self):
        try:
            with tx.PUBLISH_STATE_LOCK:
                _, active, busy = tx.verify_online_active(self.base, self.cfg)
                return self._load(active, busy)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise PublishError("snapshot_corrupt") from None

    def _load(self, active, busy):
        root = self.base / store.PUB
        history = tuple(store.history_rows(root))
        # current.yaml can be ahead of the public history during forward recovery.
        row = history[-1]
        views, metas = [], {}
        for h in history:
            states = store.generation(root, h)["documents"]
            versions = {}
            for doc, state in states.items():
                v = state["doc_version_id"]
                if (doc, v) not in metas:
                    meta = read(root / "versions" / doc / v / "meta.yaml")
                    require(meta["id"] == doc, "version_identity")
                    metas[doc, v] = meta
                versions[doc, v] = metas[doc, v]
            views.append(GenerationHistoryView(h["generation_id"], states, versions))
        gen = store.generation(root, row)
        directory = root / "generations" / row["generation_id"]
        index = read(directory / "index.yaml")
        docs = gen["documents"]
        for d in index["documents"]:
            d.update(docs[d["id"]])
        graphs = []
        for i, name in enumerate(("knowledge_graph.yaml", "entity_relations.yaml")):
            edges = read(directory / name)["edges"]
            graphs.append({"edges": store.normalize_edges(edges, docs, i, legacy=row["generation_id"] == "G1")})
        metadata, texts, summaries = {}, {}, {}
        for doc, state in docs.items():
            if state["status"] == "deleted":
                continue
            version = doc + "/" + state["doc_version_id"]
            folder = root / "versions" / version
            metadata[doc] = metas[doc, state["doc_version_id"]]
            require(metadata[doc]["id"] == doc)
            if "raw.txt" in gen["objects"]["versions/" + version]:
                texts[doc] = (folder / "raw.txt").read_bytes().decode("utf8")
            else:
                require(state["status"] == "legacy_error", "missing_raw_text")
            if state["status"] == "compiled":
                summary = read(root / "derived" / version / state["compile_id"] / "summary.yaml")
                require(summary["doc_id"] == doc and isinstance(summary["abstract"], str))
                summaries[doc] = summary
        return PublishedSnapshot(self.base, row, gen, index, read(directory / "global_ontology.yaml"),
                                 *graphs, metadata, texts, summaries, busy, history, tuple(views),
                                 *_management(self.base, history, docs, active))


def check_output(base, target):
    """Verify both the lexical chain and final inode immediately before operational writes."""
    base, target = Path(base).absolute(), Path(target).absolute()
    require(target.is_relative_to(base) and ".." not in target.parts, "unsafe_output")
    path = base
    for part in target.relative_to(base).parts:
        path = path / part
        require(not redirected(path), "unsafe_output")
    physical = realpath_norm(target)
    require(physical.is_relative_to(realpath_norm(base)) and
            not any(physical.is_relative_to(realpath_norm(base / d)) for d in (store.PUB, store.RECEIPTS))
            and (not present(target) or target.is_file() and target.stat().st_nlink == 1), "unsafe_output")
    return target


def snapshot_for(base):
    """Standalone tools use the same admission rule as requests."""
    from api.publish_binding import LOCAL, INTENT, STAGING_INTENT, CLEANUP_INTENT
    snap = active_snapshot()
    if snap:
        return snap
    base = Path(base)
    if any(present(base / n) for n in (
            LOCAL, store.PUB, store.RECEIPTS, INTENT, STAGING_INTENT, CLEANUP_INTENT)):
        return PublishedSnapshotReader(base).load()
    return None
